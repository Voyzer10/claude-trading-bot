"""Durable, idempotent ingestion store (Downloader Readiness V2, sections 5 and 10).

Layers under one root (``layout.IngestionLayout``):

* ``raw/``: immutable, content-addressed JSON envelopes of each delivery, exactly as the provider adapter returned it.
  They are written before the normalized transaction and never rewritten.
* ``normalized/ingestion.sqlite3``: one SQLite database (WAL, ``synchronous=FULL``) holding

  - the normalized ``bars`` table. Its primary key is the bar identity (provider, feed, security_id,
    mapping_version, timeframe, adjustment, start_utc);
  - the chunk ledger (``chunks``), which is the durable acknowledgement;
  - every delivery attempt (``deliveries``);
  - ``conflicts`` and ``quality_reports``;
  - the ``raw_index`` of raw envelopes.

Delivery semantics: at-least-once delivery into an idempotent sink. ``commit()`` runs in one ``BEGIN IMMEDIATE``
transaction, which serializes writers across threads and processes:

* a new primary key is inserted;
* an identical row (same canonical body hash) is accepted and counted (``identical``);
* a different row for an existing primary key is never overwritten. It is recorded in ``conflicts``, and the
  whole delivery is quarantined: none of its new rows is inserted either (outcome ``CONFLICT_QUARANTINED``, the
  held-back rows are counted in ``withheld``). A chunk is therefore never half-applied;
* the same key twice inside one delivery: an identical copy is dropped before the write and counted
  (``batch_duplicates``); a different copy is a conflict and quarantines the delivery. In that ``conflicts`` row
  ``existing_row_sha256`` is the hash of the first in-batch copy, not of a stored row, and ``kind`` is ``IN_BATCH``
  (``STORED`` for a conflict with a stored row; R4-02);
* each acknowledged chunk's exact key set is kept in ``chunk_members``. A redelivery of an acknowledged chunk whose
  rows all match but whose key set differs (a subset, a superset, or a different set of the same size) is not an
  identical redelivery: it is quarantined the same way (``REDELIVERY_CONTENT_MISMATCH``). Identity is decided by
  key membership, never by a row count. ``deliveries`` keeps every attempt with its own content hash;
* one superset is allowed: a re-check backfill. When the ledger is clean, the acknowledged delivery's DQ report said
  ``recheck_required``, and the new delivery contains every acknowledged key, adds keys and has no conflict, the new
  rows are inserted (``RECHECK_BACKFILLED``, clean) and the ledger moves to the new delivery's key set, counts,
  content and report;
* a quarantined delivery for a chunk with no ledger entry writes **no** ledger row (it is visible in
  ``deliveries`` and ``conflicts``), so a later corrected delivery of that chunk is committed normally;
* ``CONFLICT_QUARANTINED`` in the ledger is sticky: no later delivery clears it. A later delivery that is itself
  clean is recorded as ``CONFLICT_UNRESOLVED`` (not clean, nothing inserted, ledger unchanged), so checkpoint repair
  and backfill never treat the chunk as acknowledged. Clearing a conflict needs a review (not implemented here).
  A ``REDELIVERY_CONTENT_MISMATCH`` status is reset by a clean redelivery of exactly the acknowledged key set;
* the chunk ledger row is written in the same transaction, so "bars present" and "chunk acknowledged" cannot diverge.

A failure anywhere inside the transaction rolls everything back, so a partial chunk can never be committed. The
checkpoint (a separate file, see ``checkpoints``) advances only after ``commit()`` has returned its acknowledgement.

Fault-injection points (``fault_hook(name)``) exist for the crash tests only:

* ``before_write``
* ``raw_written``
* ``mid_write`` (after the first row of the transaction)
* ``before_commit``
* ``after_commit``

Storage is restricted to a temporary directory unless an owner authorization reference is supplied. This task never
supplies one, so nothing is written to the canonical datasets. "Temporary" means under ``tempfile.gettempdir()``,
which follows the TMPDIR / TEMP / TMP environment variables: the check stops accidents, not a deliberate override.
A supplied reference must match ``OWNER_AUTH_REF_PATTERN`` (``OWNER-AUTH-YYYY-MM-DD-<id>``, naming a written owner
decision); it is recorded in the store's ``meta`` table and in every run manifest. The format check cannot prove
the decision exists: that is the evidence package's job.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..providers.contracts import BarsResult, ProviderBar, ProviderPolicyError, canonical_sha256
from ._fsutil import read_text_with_retry, replace_with_retry
from .identity import SymbolIdentity

STORE_SCHEMA_VERSION = "ingestion-store-1.3.0"
_PK = ("provider_id", "feed", "security_id", "mapping_version", "timeframe", "adjustment", "start_utc")

_DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bars (
  provider_id TEXT NOT NULL, feed TEXT NOT NULL, security_id TEXT NOT NULL, mapping_version TEXT NOT NULL,
  timeframe TEXT NOT NULL, adjustment TEXT NOT NULL, start_utc TEXT NOT NULL,
  symbol TEXT NOT NULL, end_utc TEXT NOT NULL, open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL,
  close TEXT NOT NULL, volume TEXT NOT NULL, trade_count INTEGER, vwap TEXT, session_class TEXT NOT NULL,
  source_record_id TEXT NOT NULL, row_sha256 TEXT NOT NULL, chunk_id TEXT NOT NULL, run_id TEXT NOT NULL,
  PRIMARY KEY (provider_id, feed, security_id, mapping_version, timeframe, adjustment, start_utc)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS chunks (
  chunk_id TEXT PRIMARY KEY, request_json TEXT NOT NULL, first_run_id TEXT NOT NULL, status TEXT NOT NULL,
  bar_count INTEGER NOT NULL, inserted INTEGER NOT NULL, identical INTEGER NOT NULL, conflicts INTEGER NOT NULL,
  content_sha256 TEXT NOT NULL, dq_report_sha256 TEXT NOT NULL, raw_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, chunk_id TEXT NOT NULL, run_id TEXT NOT NULL, content_sha256 TEXT NOT NULL,
  outcome TEXT NOT NULL, inserted INTEGER NOT NULL, identical INTEGER NOT NULL, conflicts INTEGER NOT NULL,
  dq_status TEXT NOT NULL, dq_report_sha256 TEXT NOT NULL, batch_duplicates INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS chunk_members (
  chunk_id TEXT NOT NULL, pk_json TEXT NOT NULL, row_sha256 TEXT NOT NULL, PRIMARY KEY (chunk_id, pk_json)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS conflicts (
  conflict_id TEXT PRIMARY KEY, pk_json TEXT NOT NULL, existing_row_sha256 TEXT NOT NULL,
  incoming_row_sha256 TEXT NOT NULL, incoming_json TEXT NOT NULL, chunk_id TEXT NOT NULL, run_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('STORED', 'IN_BATCH'))
);
CREATE TABLE IF NOT EXISTS quality_reports (
  report_sha256 TEXT PRIMARY KEY, chunk_id TEXT NOT NULL, status TEXT NOT NULL, worst_severity TEXT NOT NULL,
  report_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS raw_index (
  raw_sha256 TEXT PRIMARY KEY, chunk_id TEXT NOT NULL, rel_path TEXT NOT NULL, record_count INTEGER NOT NULL
);
"""


OWNER_AUTH_REF_PATTERN = r"OWNER-AUTH-\d{4}-\d{2}-\d{2}-[A-Za-z0-9_.-]{3,64}"


def validate_owner_authorization_ref(ref: Optional[str]) -> Optional[str]:
    """None stays None (temporary storage only). Anything else must match ``OWNER_AUTH_REF_PATTERN``."""
    if ref is None:
        return None
    if not re.fullmatch(OWNER_AUTH_REF_PATTERN, str(ref)):
        raise StoreLocationError(f"owner authorization reference {ref!r} does not match {OWNER_AUTH_REF_PATTERN}")
    return str(ref)


class StoreLocationError(ProviderPolicyError):
    """The store root is outside temporary storage and no owner authorization was given."""


class StoreIntegrityError(RuntimeError):
    pass


def dec_str(x: Optional[Decimal]) -> Optional[str]:
    """Canonical Decimal text: equal values give equal text (170.50 == 170.5)."""
    if x is None:
        return None
    s = format(x.normalize(), "f")
    return "0" if s in ("-0", "") else s


def bar_row(b: ProviderBar, ident: SymbolIdentity, session_class: str) -> Dict[str, Any]:
    row = {"provider_id": b.provider_id, "feed": b.feed, "security_id": ident.security_id,
           "mapping_version": ident.mapping_version, "timeframe": b.timeframe, "adjustment": b.adjustment,
           "start_utc": b.start_utc.isoformat(), "symbol": b.symbol, "end_utc": b.end_utc.isoformat(),
           "open": dec_str(b.open), "high": dec_str(b.high), "low": dec_str(b.low), "close": dec_str(b.close),
           "volume": dec_str(b.volume), "trade_count": b.trade_count, "vwap": dec_str(b.vwap),
           "session_class": session_class, "source_record_id": b.source_record_id}
    body = {k: row[k] for k in ("end_utc", "open", "high", "low", "close", "volume", "trade_count", "vwap", "symbol")}
    row["row_sha256"] = canonical_sha256(body)
    return row


def raw_envelope(chunk_id: str, result: BarsResult) -> Dict[str, Any]:
    """Provider output as delivered (Decimal text kept verbatim, not canonicalized)."""
    return {"chunk_id": chunk_id, "provider_id": result.provider_id, "adapter_version": result.adapter_version,
            "descriptor_sha256": result.descriptor_sha256, "request": result.request.to_dict(),
            "pages_fetched": result.pages_fetched, "pagination_complete": result.pagination_complete,
            "duplicates_dropped": result.duplicates_dropped, "out_of_range_dropped": result.out_of_range_dropped,
            "notes": list(result.notes),
            "records": [{"symbol": b.symbol, "timeframe": b.timeframe, "start_utc": b.start_utc.isoformat(),
                         "end_utc": b.end_utc.isoformat(), "open": str(b.open), "high": str(b.high), "low": str(b.low),
                         "close": str(b.close), "volume": str(b.volume), "trade_count": b.trade_count,
                         "vwap": None if b.vwap is None else str(b.vwap), "provider_id": b.provider_id, "feed": b.feed,
                         "adjustment": b.adjustment, "source_record_id": b.source_record_id}
                        for s in sorted(result.bars_by_symbol) for b in result.bars_by_symbol[s]]}


CLEAN_OUTCOMES = ("COMMITTED", "IDENTICAL_REDELIVERY", "RECHECK_BACKFILLED")
QUARANTINE_OUTCOMES = ("CONFLICT_QUARANTINED", "REDELIVERY_CONTENT_MISMATCH")
# a delivery that is itself clean, for a chunk whose ledger says CONFLICT_QUARANTINED: the conflict is sticky (it is
# never cleared by a later delivery), nothing is inserted and the ledger is not changed. Clearing needs a review.
HOLD_OUTCOMES = ("CONFLICT_UNRESOLVED",)


@dataclass(frozen=True)
class Ack:
    chunk_id: str
    outcome: str             # COMMITTED | IDENTICAL_REDELIVERY | RECHECK_BACKFILLED | CONFLICT_QUARANTINED
    #                          | REDELIVERY_CONTENT_MISMATCH | CONFLICT_UNRESOLVED | REJECTED_DQ
    durable: bool            # True only after the transaction committed
    inserted: int
    identical: int
    conflicts: int
    content_sha256: str
    dq_status: str
    dq_report_sha256: str
    raw_sha256: str
    withheld: int = 0        # new rows not inserted because the delivery was quarantined
    batch_duplicates: int = 0  # identical copies of a row inside this delivery, dropped before the write

    @property
    def clean(self) -> bool:
        return self.durable and self.outcome in CLEAN_OUTCOMES

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


def _pk_json(row: Mapping[str, Any]) -> str:
    return json.dumps([row[k] for k in _PK], separators=(",", ":"))


def _is_under(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


class IngestionStore:
    def __init__(self, root: str, *, owner_authorization_ref: Optional[str] = None,
                 fault_hook: Optional[Callable[[str], None]] = None, busy_timeout_ms: int = 30000) -> None:
        self.root = Path(root)
        owner_authorization_ref = validate_owner_authorization_ref(owner_authorization_ref)
        if not _is_under(self.root, Path(tempfile.gettempdir())) and owner_authorization_ref is None:
            raise StoreLocationError(f"store root {root!r} is outside temporary storage; persistent ingestion needs an "
                                     "owner authorization reference (not granted in this task)")
        self.owner_authorization_ref = owner_authorization_ref
        self._hook = fault_hook or (lambda name: None)
        self._busy = busy_timeout_ms
        (self.root / "raw").mkdir(parents=True, exist_ok=True)
        (self.root / "normalized").mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "normalized" / "ingestion.sqlite3"
        self._init_lock = threading.Lock()
        with self._init_lock:
            con = self._connect()
            try:
                # R4-03: refuse another schema version before any table is created in it
                has_meta = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
                old = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() if has_meta else None
                if old is not None and old[0] != STORE_SCHEMA_VERSION:
                    raise StoreIntegrityError(f"store schema {old[0]!r} != {STORE_SCHEMA_VERSION!r}")
                con.executescript(_DDL)
                cur = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                if cur is None:
                    con.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)", (STORE_SCHEMA_VERSION,))
                elif cur[0] != STORE_SCHEMA_VERSION:
                    raise StoreIntegrityError(f"store schema {cur[0]!r} != {STORE_SCHEMA_VERSION!r}")
                if owner_authorization_ref is not None:
                    con.execute("INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)",
                                (f"owner_authorization_ref:{owner_authorization_ref}", owner_authorization_ref))
            finally:
                con.close()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=self._busy / 1000.0, isolation_level=None)
        con.execute(f"PRAGMA busy_timeout={int(self._busy)}")
        # Switching a new database to WAL takes an exclusive lock and does not wait on busy_timeout: when two
        # processes open a fresh store together one gets "database is locked". Retry within the busy budget.
        deadline = time.monotonic() + self._busy / 1000.0
        while True:
            try:
                con.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or time.monotonic() > deadline:
                    con.close()
                    raise
                time.sleep(0.05)
        con.execute("PRAGMA synchronous=FULL")
        con.execute("PRAGMA foreign_keys=ON")
        return con

    # ------------------------------------------------------------------ raw layer
    def write_raw(self, chunk_id: str, result: BarsResult) -> Tuple[str, str, int]:
        env = raw_envelope(chunk_id, result)
        data = json.dumps(env, sort_keys=True, separators=(",", ":")).encode("utf-8")
        sha = canonical_sha256(env)
        rel = f"raw/{result.provider_id}/{chunk_id[:2]}/{chunk_id}/{sha}.json"
        p = self.root / rel
        def same() -> bool:
            return canonical_sha256(json.loads(read_text_with_retry(p))) == sha

        if p.exists():
            if not same():
                raise StoreIntegrityError(f"raw envelope {rel} exists with different content")
            return rel, sha, len(env["records"])
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        replace_with_retry(str(tmp), str(p), same_content=same)
        if not same():
            raise StoreIntegrityError(f"raw envelope {rel} has different content after write")
        return rel, sha, len(env["records"])

    # ------------------------------------------------------------------ commit
    def commit(self, *, chunk_id: str, run_id: str, result: BarsResult, rows: Sequence[Dict[str, Any]],
               report: Mapping[str, Any]) -> Ack:
        """Durably apply one delivery. ``rows`` must already be DQ-passed normalized rows; a FAIL report commits no rows."""
        self._hook("before_write")
        raw_rel, raw_sha, n_raw = self.write_raw(chunk_id, result)
        self._hook("raw_written")
        content = result.content_sha256()
        dq_status, dq_sha = str(report["status"]), str(report["report_sha256"])
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            try:
                inserted = identical = conflicts = withheld = batch_dups = 0
                prev = con.execute("SELECT status, bar_count, dq_report_sha256 FROM chunks WHERE chunk_id=?",
                                   (chunk_id,)).fetchone()
                # R4-05: fail closed if the persisted ledger bar_count disagrees with its acknowledged key set
                members = ({k for (k,) in con.execute("SELECT pk_json FROM chunk_members WHERE chunk_id=?",
                                                      (chunk_id,))} if prev is not None else set())
                if prev is not None and len(members) != int(prev[1]):
                    raise StoreIntegrityError(
                        f"chunk {chunk_id}: ledger bar_count {int(prev[1])} != {len(members)} members"
                    )
                unique: List[Dict[str, Any]] = []
                if dq_status == "PASS":
                    fresh: List[Dict[str, Any]] = []
                    seen: Dict[Tuple[Any, ...], str] = {}
                    first_write = True
                    for r in rows:
                        key = tuple(r[k] for k in _PK)
                        if key in seen:
                            # same key twice in one delivery: an identical copy is dropped (and counted); a
                            # different copy is a conflict, so the whole delivery is quarantined
                            if seen[key] == r["row_sha256"]:
                                batch_dups += 1
                            else:
                                conflicts += 1
                                cid = canonical_sha256([list(key), seen[key], r["row_sha256"], "in-batch"])
                                con.execute("INSERT OR IGNORE INTO conflicts VALUES(?,?,?,?,?,?,?,?)",
                                            (cid, json.dumps(list(key)), seen[key], r["row_sha256"],
                                             json.dumps(r, sort_keys=True), chunk_id, run_id, "IN_BATCH"))
                            continue
                        seen[key] = r["row_sha256"]
                        unique.append(r)
                        cur = con.execute("SELECT row_sha256 FROM bars WHERE provider_id=? AND feed=? AND security_id=? "
                                          "AND mapping_version=? AND timeframe=? AND adjustment=? AND start_utc=?", key).fetchone()
                        if cur is None:
                            fresh.append(r)
                        elif cur[0] == r["row_sha256"]:
                            identical += 1
                        else:
                            conflicts += 1
                            cid = canonical_sha256([list(key), cur[0], r["row_sha256"]])
                            con.execute("INSERT OR IGNORE INTO conflicts VALUES(?,?,?,?,?,?,?,?)",
                                        (cid, json.dumps(list(key)), cur[0], r["row_sha256"],
                                         json.dumps(r, sort_keys=True), chunk_id, run_id, "STORED"))
                            if first_write:
                                first_write = False
                                self._hook("mid_write")
                    new_keys = {_pk_json(r) for r in unique}
                    # the acknowledged delivery's exact key set (not a count): a redelivery is identical only if it
                    # has the same keys; a re-check backfill must contain every acknowledged key and add some
                    mismatch = prev is not None and not conflicts and new_keys != members
                    backfill = (mismatch and members < new_keys and prev[0] in CLEAN_OUTCOMES
                                and self._report_requires_recheck(con, prev[2]))
                    if backfill:
                        mismatch = False
                    sticky = prev is not None and prev[0] == "CONFLICT_QUARANTINED"
                    if conflicts or mismatch:
                        withheld = len(fresh)
                        outcome = "CONFLICT_QUARANTINED" if conflicts else "REDELIVERY_CONTENT_MISMATCH"
                    elif sticky:
                        withheld = len(fresh)
                        outcome = "CONFLICT_UNRESOLVED"
                    else:
                        for r in fresh:
                            cols = list(r.keys()) + ["chunk_id", "run_id"]
                            con.execute(f"INSERT INTO bars({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                                        [r[c] for c in r] + [chunk_id, run_id])
                            inserted += 1
                            if first_write:
                                first_write = False
                                self._hook("mid_write")
                        outcome = ("RECHECK_BACKFILLED" if backfill else
                                   "IDENTICAL_REDELIVERY" if (identical and not inserted) else "COMMITTED")
                    if first_write and rows:
                        self._hook("mid_write")
                else:
                    outcome = "REJECTED_DQ"
                con.execute("INSERT OR IGNORE INTO quality_reports VALUES(?,?,?,?,?)",
                            (dq_sha, chunk_id, dq_status, str(report["worst_severity"]),
                             json.dumps(report, sort_keys=True, separators=(",", ":"))))
                con.execute("INSERT OR IGNORE INTO raw_index VALUES(?,?,?,?)", (raw_sha, chunk_id, raw_rel, n_raw))
                con.execute("INSERT INTO deliveries(chunk_id, run_id, content_sha256, outcome, inserted, identical, "
                            "conflicts, dq_status, dq_report_sha256, batch_duplicates) VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (chunk_id, run_id, content, outcome, inserted, identical, conflicts, dq_status, dq_sha,
                             batch_dups))
                if outcome not in ("REJECTED_DQ",) + HOLD_OUTCOMES:
                    if prev is None:
                        if outcome in CLEAN_OUTCOMES:      # a quarantined first delivery is not an acknowledgement
                            con.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                        (chunk_id, json.dumps(result.request.to_dict(), sort_keys=True), run_id,
                                         outcome, len(unique), inserted, identical, conflicts, content, dq_sha, raw_sha))
                            self._write_members(con, chunk_id, unique)
                    elif outcome in QUARANTINE_OUTCOMES:
                        # the ledger keeps the acknowledged delivery's counts and key set; its status says the chunk
                        # needs review. CONFLICT_QUARANTINED is sticky: it is never reset by a later delivery.
                        new_status = "CONFLICT_QUARANTINED" if "CONFLICT_QUARANTINED" in (prev[0], outcome) else outcome
                        con.execute("UPDATE chunks SET status=?, conflicts=conflicts+? WHERE chunk_id=?",
                                    (new_status, conflicts, chunk_id))
                    elif outcome == "RECHECK_BACKFILLED":
                        # SET reads the old row: identical = rows of this chunk inserted by other chunks
                        con.execute("UPDATE chunks SET status=?, bar_count=?, inserted=inserted+?, "
                                    "identical=? - (inserted + ?), content_sha256=?, dq_report_sha256=?, raw_sha256=? "
                                    "WHERE chunk_id=?",
                                    (outcome, len(unique), inserted, len(unique), inserted, content, dq_sha, raw_sha,
                                     chunk_id))
                        self._write_members(con, chunk_id, unique)
                    elif prev[0] == "REDELIVERY_CONTENT_MISMATCH":
                        # only a key-set mismatch is cleared by a clean redelivery of the acknowledged key set
                        con.execute("UPDATE chunks SET status=? WHERE chunk_id=?", (outcome, chunk_id))
                self._hook("before_commit")
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
        finally:
            con.close()
        self._hook("after_commit")
        return Ack(chunk_id=chunk_id, outcome=outcome, durable=outcome != "REJECTED_DQ", inserted=inserted,
                   identical=identical, conflicts=conflicts, content_sha256=content, dq_status=dq_status,
                   dq_report_sha256=dq_sha, raw_sha256=raw_sha, withheld=withheld, batch_duplicates=batch_dups)

    @staticmethod
    def _write_members(con: sqlite3.Connection, chunk_id: str, rows: Sequence[Dict[str, Any]]) -> None:
        con.executemany("INSERT OR IGNORE INTO chunk_members VALUES(?,?,?)",
                        [(chunk_id, _pk_json(r), r["row_sha256"]) for r in rows])

    @staticmethod
    def _report_requires_recheck(con: sqlite3.Connection, report_sha: str) -> bool:
        r = con.execute("SELECT report_json FROM quality_reports WHERE report_sha256=?", (report_sha,)).fetchone()
        return bool(r is not None and json.loads(r[0]).get("recheck_required") is True)

    # ------------------------------------------------------------------ reads
    def recheck_required_chunks(self) -> List[str]:
        """Durable list (survives crashes and resumes): acknowledged chunks whose current DQ report needs a re-check."""
        con = self._connect()
        try:
            rows = con.execute("SELECT c.chunk_id, q.report_json FROM chunks c JOIN quality_reports q "
                               "ON q.report_sha256 = c.dq_report_sha256 ORDER BY c.chunk_id").fetchall()
        finally:
            con.close()
        return [cid for cid, rj in rows if json.loads(rj).get("recheck_required") is True]

    def committed(self, chunk_id: str) -> Optional[Ack]:
        con = self._connect()
        try:
            r = con.execute("SELECT status, bar_count, inserted, identical, conflicts, content_sha256, dq_report_sha256, "
                            "raw_sha256 FROM chunks WHERE chunk_id=?", (chunk_id,)).fetchone()
        finally:
            con.close()
        if r is None:
            return None
        return Ack(chunk_id=chunk_id, outcome=r[0], durable=True, inserted=r[2], identical=r[3], conflicts=r[4],
                   content_sha256=r[5], dq_status="PASS", dq_report_sha256=r[6], raw_sha256=r[7])

    def query(self, sql: str, params: Sequence[Any] = ()) -> List[Tuple[Any, ...]]:
        if not sql.lstrip().upper().startswith("SELECT"):
            raise StoreIntegrityError("query() is read-only")
        con = self._connect()
        try:
            return con.execute(sql, tuple(params)).fetchall()
        finally:
            con.close()

    def counts(self) -> Dict[str, int]:
        return {t: self.query(f"SELECT COUNT(*) FROM {t}")[0][0]
                for t in ("bars", "chunks", "deliveries", "conflicts", "quality_reports", "raw_index")}

    def bars_digest(self) -> str:
        rows = self.query("SELECT provider_id, feed, security_id, mapping_version, timeframe, adjustment, start_utc, "
                          "row_sha256 FROM bars ORDER BY 1,2,3,4,5,6,7")
        return canonical_sha256([list(r) for r in rows])

    def verify_integrity(self) -> Dict[str, Any]:
        """Recompute every row hash; check every chunk's raw envelope exists with its hash; check each acknowledged
        chunk's key set against the ledger and the stored bars; SQLite integrity_check."""
        problems: List[str] = []
        ic = self.query("SELECT 1 FROM bars LIMIT 0")  # touch
        del ic
        con = self._connect()
        try:
            if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                problems.append("sqlite integrity_check failed")
            cols = [c[1] for c in con.execute("PRAGMA table_info(bars)").fetchall()]
            for r in con.execute("SELECT * FROM bars").fetchall():
                d = dict(zip(cols, r))
                body = {k: d[k] for k in ("end_utc", "open", "high", "low", "close", "volume", "trade_count", "vwap", "symbol")}
                if canonical_sha256(body) != d["row_sha256"]:
                    problems.append(f"row hash mismatch at {d['security_id']} {d['start_utc']}")
            # R4-04: every ledger row has exactly bar_count members, every member has a ledger row and a stored bar
            # with the same row hash
            for cid, n, m in con.execute("SELECT c.chunk_id, c.bar_count, (SELECT COUNT(*) FROM chunk_members k "
                                         "WHERE k.chunk_id = c.chunk_id) FROM chunks c").fetchall():
                if n != m:
                    problems.append(f"chunk {cid}: bar_count {n} != {m} members")
            orphans = con.execute("SELECT COUNT(*) FROM chunk_members k WHERE NOT EXISTS "
                                  "(SELECT 1 FROM chunks c WHERE c.chunk_id = k.chunk_id)").fetchone()[0]
            if orphans:
                problems.append(f"{orphans} chunk members without a ledger row")
            for cid, pk, rsha in con.execute("SELECT chunk_id, pk_json, row_sha256 FROM chunk_members").fetchall():
                cur = con.execute("SELECT row_sha256 FROM bars WHERE provider_id=? AND feed=? AND security_id=? "
                                  "AND mapping_version=? AND timeframe=? AND adjustment=? AND start_utc=?",
                                  json.loads(pk)).fetchone()
                if cur is None or cur[0] != rsha:
                    problems.append(f"chunk {cid}: member {pk} missing from bars or changed")
            for sha, rel in con.execute("SELECT raw_sha256, rel_path FROM raw_index").fetchall():
                p = self.root / rel
                if not p.exists() or canonical_sha256(json.loads(read_text_with_retry(p))) != sha:
                    problems.append(f"raw envelope missing or altered: {rel}")
        finally:
            con.close()
        return {"ok": not problems, "problems": problems}
