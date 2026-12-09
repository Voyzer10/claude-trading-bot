"""Crash-safety of the durable writer and checkpoints (section 5, the ten scenarios).

Each crash runs in a real child process that hard-exits (os._exit) at an injected point. The parent then restarts
the same run in-process and checks the invariants:

* the final normalized table equals the reference run (same bars digest);
* there are no conflicts;
* every chunk is in the ledger and every checkpoint is COMPLETE;
* the integrity check passes.

Storage is a pytest tmp_path under the system temp directory.
"""
import json
import os
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from ml_data.ingestion.run import IngestionRun
from ml_data.ingestion.store import IngestionStore
from ml_data.ingestion.writer import IngestionWriter
from ml_data.providers.resumable import request_fingerprint
from ml_data.tests.ingestion import _fx

REPO = Path(__file__).resolve().parents[3]
EXPECTED_BARS = 4 * 78          # 2024-03-07 .. 03-12: Thu, Fri, Mon, Tue regular sessions, 5m


def _run(root, run_id="r", **kw):
    reg, clock = _fx.registry()
    prov = _fx.provider(reg, **{k: v for k, v in kw.items() if k in ("seed", "missing")})
    hooks = {k: v for k, v in kw.items() if k.endswith("_hook")}
    run = IngestionRun(str(root), run_id=run_id, provider=prov, registry=reg, identities=_fx.identities(),
                       calendar_id="XNYS", code_version="test", now_fn=lambda: _fx.NOW, sleeper=clock.sleep, **hooks)
    return run, run.execute(_fx.request(), chunk=timedelta(days=1)), prov


@pytest.fixture(scope="module")
def reference_digest(tmp_path_factory):
    _run_obj, m, _ = _run(tmp_path_factory.mktemp("ref"))
    assert m["status"] == "COMPLETE" and m["store"]["counts"]["bars"] == EXPECTED_BARS
    return m["store"]["bars_digest"]


def _crash(root, kind, point, nth=2):
    env = {k: v for k, v in os.environ.items() if k not in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    r = subprocess.run([sys.executable, "-m", "ml_data.tests.ingestion._crash_child", str(root), "crash", kind, point,
                        str(nth)], cwd=str(REPO), env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 77, f"child did not crash at {point}: rc={r.returncode}\n{r.stdout}\n{r.stderr}"


def _recover_and_check(root, reference_digest):
    _r, m, prov = _run(root, run_id="restart")
    assert m["status"] == "COMPLETE", m["chunks"]
    assert m["store"]["counts"]["conflicts"] == 0
    assert m["store"]["bars_digest"] == reference_digest
    store = IngestionStore(str(root))
    assert store.verify_integrity()["ok"]
    assert store.counts()["chunks"] == 6
    ck = [json.loads(p.read_text())["state"]["status"] for p in (Path(root) / "checkpoints").glob("ckpt_*.json")]
    assert len(ck) == 6 and set(ck) == {"COMPLETE"}
    return m, prov


@pytest.mark.parametrize("kind,point", [
    ("store", "before_write"),            # 1. crash before any write of chunk 2
    ("store", "mid_write"),               # 2. crash inside the staged (uncommitted) transaction
    ("store", "before_commit"),           #    crash after all rows staged, before COMMIT
    ("store", "after_commit"),            # 3. crash after the durable write, before the ack is returned
    ("event", "acked"),                   # 4. crash after the ack, before the checkpoint
    ("checkpoint", "checkpoint_tmp_written"),  # 5. crash during the checkpoint write (temp written, not replaced)
])
def test_crash_then_restart_converges_to_reference(tmp_path, reference_digest, kind, point):
    _crash(tmp_path, kind, point)
    m, prov = _recover_and_check(tmp_path, reference_digest)
    statuses = [c["status"] for c in m["chunks"]]
    if point in ("after_commit", "acked"):
        # chunk 2 is in the ledger but has no checkpoint: repaired without a request
        assert statuses[1] == "REPAIRED_FROM_LEDGER"
    if point in ("before_write", "mid_write", "before_commit"):
        assert statuses[1] == "COMPLETE"      # nothing durable for chunk 2: fetched and committed on restart
    store = IngestionStore(str(tmp_path))
    if point in ("mid_write", "before_commit"):
        # the interrupted transaction left no partial rows: chunk 2 has exactly one delivery (the restart's)
        fp = m["chunks"][1]["fingerprint"]
        assert store.query("SELECT COUNT(*) FROM deliveries WHERE chunk_id=?", [fp])[0][0] == 1


def test_checkpoint_crash_leaves_previous_state_and_orphan_tmp_is_ignored(tmp_path, reference_digest):
    _crash(tmp_path, "checkpoint", "checkpoint_tmp_written", nth=1)
    tmps = list((tmp_path / "checkpoints").glob("*.tmp"))
    assert tmps, "the crash should leave the unreplaced temp file"
    assert not list((tmp_path / "checkpoints").glob("ckpt_*.json"))
    _recover_and_check(tmp_path, reference_digest)


def test_6_restart_after_complete_makes_no_requests(tmp_path, reference_digest):
    _r, m1, _ = _run(tmp_path, run_id="first")
    _r, m2, prov = _run(tmp_path, run_id="second")
    assert m2["status"] == "COMPLETE" and prov.calls == 0
    assert {c["status"] for c in m2["chunks"]} == {"SKIPPED_ALREADY_COMPLETE"}
    assert m2["store"]["bars_digest"] == reference_digest
    assert m2["rate_limits"]["scopes"]["fake:test"]["granted"] == 0


def test_checkpoint_without_ledger_is_not_trusted(tmp_path, reference_digest):
    _run(tmp_path, run_id="first")
    db = tmp_path / "normalized"
    for p in db.iterdir():
        p.unlink()                              # storage lost, checkpoints survive
    _r, m, prov = _run(tmp_path, run_id="second")
    assert prov.calls == 6 and m["store"]["bars_digest"] == reference_digest


def _writer(root, run_id="w"):
    store = IngestionStore(str(root))
    return store, IngestionWriter(store, descriptor=_fx.permitted_descriptor(), run_id=run_id, calendar_id="XNYS",
                                  identities=_fx.identities())


def _one_chunk(seed=7):
    reg, _ = _fx.registry()
    prov = _fx.provider(reg, seed=seed)
    req = _fx.request(end=_fx.request().start_utc + timedelta(days=1))
    res = prov.fetch_bars(req)
    d = prov.descriptor
    return request_fingerprint(d.provider_id, d.adapter_version, req), res


def test_7_identical_redelivery_is_accepted_without_change(tmp_path):
    store, w = _writer(tmp_path)
    fp, res = _one_chunk()
    a1 = w.commit(fp, res)
    digest = store.bars_digest()
    a2 = w.commit(fp, res)
    assert a1.outcome == "COMMITTED" and a1.inserted == 78
    assert a2.outcome == "IDENTICAL_REDELIVERY" and a2.inserted == 0 and a2.identical == 78 and a2.clean
    assert store.bars_digest() == digest and store.counts()["deliveries"] == 2 and store.counts()["conflicts"] == 0


def test_8_conflicting_redelivery_is_recorded_never_overwritten(tmp_path):
    store, w = _writer(tmp_path)
    fp, res = _one_chunk(seed=7)
    _fp2, other = _one_chunk(seed=99)             # same keys, different prices
    w.commit(fp, res)
    digest = store.bars_digest()
    ack = w.commit(fp, other)
    assert ack.outcome == "CONFLICT_QUARANTINED" and ack.conflicts == 78 and not ack.clean
    assert store.bars_digest() == digest            # original rows untouched
    assert store.counts()["conflicts"] == 78
    assert store.query("SELECT status FROM chunks WHERE chunk_id=?", [fp])[0][0] == "CONFLICT_QUARANTINED"


def test_8c_conflict_through_the_run_writes_a_conflict_checkpoint_and_stops(tmp_path):
    """End to end (R1-06): no clean ledger entry for the new chunks, the provider returns other prices for keys that
    are already stored. The run must quarantine, checkpoint CONFLICT, stop, and say CONFLICT in its manifest."""
    _r, m1, _p = _run(tmp_path, run_id="first", seed=7)
    assert m1["status"] == "COMPLETE"
    store = IngestionStore(str(tmp_path))
    digest, bars = store.bars_digest(), store.counts()["bars"]
    reg, clock = _fx.registry()
    prov = _fx.provider(reg, seed=99)
    run = IngestionRun(str(tmp_path), run_id="second", provider=prov, registry=reg, identities=_fx.identities(),
                       calendar_id="XNYS", code_version="t", now_fn=lambda: _fx.NOW, sleeper=clock.sleep)
    m2 = run.execute(_fx.request(), chunk=timedelta(days=2))     # new chunk ids, same bar keys: no ledger entry
    assert m2["status"] == "CONFLICT"
    assert [c["status"] for c in m2["chunks"]] == ["CONFLICT"]   # stopped at the first chunk
    ckpts = [json.loads(p.read_text(encoding="utf-8")) for p in (tmp_path / "checkpoints").glob("ckpt_*.json")]
    conflict = [c for c in ckpts if c.get("state", {}).get("status") == "CONFLICT"]
    assert len(conflict) == 1 and conflict[0]["state"]["ack_outcome"] == "CONFLICT_QUARANTINED"
    assert store.bars_digest() == digest and store.counts()["bars"] == bars and store.counts()["conflicts"] > 0


def test_8d_quarantine_backfill_and_partial_redelivery(tmp_path):
    """R1-07 / R2-02: a delivery with one conflicting row inserts none of its new rows and leaves no ledger row, so a
    corrected delivery of that chunk commits; a re-check superset of a recheck_required chunk is backfilled; a subset
    redelivery is flagged, never counted as identical."""
    from datetime import datetime, timezone

    store, w = _writer(tmp_path)
    utc = timezone.utc
    req1 = _fx.request(start=datetime(2024, 3, 8, tzinfo=utc), end=datetime(2024, 3, 9, tzinfo=utc))
    fri = _fx.session_slots(datetime(2024, 3, 8, 14, 30, tzinfo=utc), 78)
    mon = _fx.session_slots(datetime(2024, 3, 11, 13, 30, tzinfo=utc), 78)    # after the DST change
    full = [_fx.bar("AAPL", t, c="100.50") for t in fri]
    a1 = w.commit("c1", _fx.result(req1, {"AAPL": full[:76]}))               # 2 bars missing: under the threshold
    assert a1.outcome == "COMMITTED" and a1.inserted == 76 and store.recheck_required_chunks() == ["c1"]
    # re-check: the superset adds the 2 missing bars and matches every stored row -> backfilled, clean
    sup = w.commit("c1", _fx.result(req1, {"AAPL": full}))
    assert sup.outcome == "RECHECK_BACKFILLED" and sup.clean and sup.inserted == 2 and store.counts()["bars"] == 78
    led = store.committed("c1")
    assert led.outcome == "RECHECK_BACKFILLED" and led.inserted + led.identical == 78
    assert store.recheck_required_chunks() == []
    digest = store.bars_digest()
    sub = w.commit("c1", _fx.result(req1, {"AAPL": full[:75]}))              # subset: every row matches
    assert sub.outcome == "REDELIVERY_CONTENT_MISMATCH" and not sub.clean and sub.inserted == 0
    assert store.query("SELECT status FROM chunks WHERE chunk_id=?", ["c1"])[0][0] == "REDELIVERY_CONTENT_MISMATCH"
    again = w.commit("c1", _fx.result(req1, {"AAPL": full}))                 # a clean redelivery resets the status
    assert again.outcome == "IDENTICAL_REDELIVERY" and store.committed("c1").clean
    # mixed delivery for a new chunk: 1 conflict + 78 new rows -> quarantined whole, no ledger row
    req2 = _fx.request(start=datetime(2024, 3, 8, tzinfo=utc), end=datetime(2024, 3, 12, tzinfo=utc))
    good = list(full) + [_fx.bar("AAPL", t, c="100.50") for t in mon]
    mixed = list(good)
    mixed[0] = _fx.bar("AAPL", fri[0], c="99.00")
    a2 = w.commit("c2", _fx.result(req2, {"AAPL": mixed}))
    assert a2.outcome == "CONFLICT_QUARANTINED" and a2.conflicts == 1 and a2.inserted == 0 and a2.withheld == 78
    assert not a2.clean and store.bars_digest() == digest and store.committed("c2") is None
    # the corrected delivery of the same chunk converges (R2-02a: no permanently stuck chunk)
    a3 = w.commit("c2", _fx.result(req2, {"AAPL": good}))
    assert a3.outcome == "COMMITTED" and a3.clean and a3.inserted == 78 and store.counts()["bars"] == 156


def _march8(n=78, c="100.50"):
    from datetime import datetime, timezone

    utc = timezone.utc
    req = _fx.request(start=datetime(2024, 3, 8, tzinfo=utc), end=datetime(2024, 3, 9, tzinfo=utc))
    return req, [_fx.bar("AAPL", t, c=c) for t in _fx.session_slots(datetime(2024, 3, 8, 14, 30, tzinfo=utc), n)]


def test_8e_backfill_needs_every_acknowledged_key_not_just_the_count(tmp_path):
    """R3-01: acknowledged {0..75} (re-check required). A delivery that drops bar 75, repeats bar 0 (an identical
    in-batch duplicate, a DQ WARNING only) and adds 76 has as many matching rows as the ledger count. It must not
    be backfilled: it is a key-set mismatch, nothing is inserted."""
    store, w = _writer(tmp_path)
    req, full = _march8()
    a1 = w.commit("c1", _fx.result(req, {"AAPL": full[:76]}))
    assert a1.outcome == "COMMITTED" and store.recheck_required_chunks() == ["c1"]
    digest = store.bars_digest()
    abuse = full[:75] + [full[0], full[76]]
    a2 = w.commit("c1", _fx.result(req, {"AAPL": abuse}))
    assert a2.outcome == "REDELIVERY_CONTENT_MISMATCH" and not a2.clean and a2.inserted == 0
    assert a2.batch_duplicates == 1 and a2.withheld == 1
    assert store.bars_digest() == digest and not store.committed("c1").clean
    # the honest superset (every acknowledged key + the missing ones) is NOT backfilled from a mismatch status
    a3 = w.commit("c1", _fx.result(req, {"AAPL": full}))
    assert a3.outcome == "REDELIVERY_CONTENT_MISMATCH" and a3.inserted == 0 and store.bars_digest() == digest
    # more keys than acknowledged but one acknowledged key missing (drop 75, add 76 and 77): not a superset
    store2, w2 = _writer(tmp_path / "s2")
    w2.commit("c1", _fx.result(req, {"AAPL": full[:76]}))
    d2 = store2.bars_digest()
    b = w2.commit("c1", _fx.result(req, {"AAPL": full[:75] + full[76:]}))
    assert b.outcome == "REDELIVERY_CONTENT_MISMATCH" and b.inserted == 0 and store2.bars_digest() == d2


def test_8f_superset_without_recheck_or_after_a_conflict_is_never_backfilled(tmp_path):
    """R3-02: the two guards of RECHECK_BACKFILLED. (i) the acknowledged report did not ask for a re-check;
    (ii) the ledger is quarantined (conflict). Both supersets are refused and insert nothing."""
    store, w = _writer(tmp_path)
    req, full = _march8()
    # (i) a full clean chunk, no re-check needed; a superset of it (extended-hours bar) is a mismatch
    a1 = w.commit("c1", _fx.result(req, {"AAPL": full}))
    assert a1.outcome == "COMMITTED" and store.recheck_required_chunks() == []
    from datetime import timedelta as _td
    extra = _fx.bar("AAPL", full[0].start_utc - _td(minutes=5))              # pre-market slot, new key
    digest = store.bars_digest()
    sup = w.commit("c1", _fx.result(req, {"AAPL": [extra] + full}))
    assert sup.dq_status == "PASS", "fixture must reach the store"
    assert sup.outcome == "REDELIVERY_CONTENT_MISMATCH" and sup.inserted == 0 and store.bars_digest() == digest
    # (ii) a re-check chunk that took a conflict: a later clean superset stays held, the conflict is sticky (R3-06)
    store2, w2 = _writer(tmp_path / "s2")
    w2.commit("c2", _fx.result(req, {"AAPL": full[:76]}))
    assert store2.recheck_required_chunks() == ["c2"]
    bad = list(full[:76])
    bad[3] = _fx.bar("AAPL", full[3].start_utc, c="99.00")
    q = w2.commit("c2", _fx.result(req, {"AAPL": bad}))
    assert q.outcome == "CONFLICT_QUARANTINED" and q.conflicts == 1
    d2 = store2.bars_digest()
    held = w2.commit("c2", _fx.result(req, {"AAPL": full}))
    assert held.outcome == "REDELIVERY_CONTENT_MISMATCH" and not held.clean and held.inserted == 0
    assert held.withheld == 2
    assert store2.bars_digest() == d2
    assert store2.query("SELECT status FROM chunks WHERE chunk_id=?", ["c2"])[0][0] == "CONFLICT_QUARANTINED"


def test_8g_a_conflict_is_sticky_against_an_identical_redelivery(tmp_path):
    """R3-06: after CONFLICT_QUARANTINED, a redelivery identical to the acknowledged one does not clear the status;
    the ledger stays unclean, so neither checkpoint repair nor a backfill can treat the chunk as acknowledged."""
    store, w = _writer(tmp_path)
    fp, res = _one_chunk(seed=7)
    _fp, other = _one_chunk(seed=99)
    w.commit(fp, res)
    w.commit(fp, other)
    again = w.commit(fp, res)
    assert again.outcome == "CONFLICT_UNRESOLVED" and not again.clean and again.durable
    led = store.committed(fp)
    assert led.outcome == "CONFLICT_QUARANTINED" and not led.clean
    outcomes = [r[0] for r in store.query("SELECT outcome FROM deliveries WHERE chunk_id=? ORDER BY seq", [fp])]
    assert outcomes == ["COMMITTED", "CONFLICT_QUARANTINED", "CONFLICT_UNRESOLVED"]


def test_8h_in_batch_duplicates_are_dropped_or_quarantined_never_crash(tmp_path):
    """R3-03: an identical copy inside one delivery is dropped and counted (no IntegrityError); a different copy of
    the same key inside one delivery (reaching the store) quarantines the whole delivery."""
    from ml_data.ingestion.store import bar_row

    store, w = _writer(tmp_path)
    req, full = _march8()
    a = w.commit("c1", _fx.result(req, {"AAPL": full + [full[10], full[20]]}))
    assert a.outcome == "COMMITTED" and a.clean and a.inserted == 78 and a.batch_duplicates == 2
    assert store.counts()["bars"] == 78 and store.verify_integrity()["ok"]
    assert store.query("SELECT bar_count FROM chunks WHERE chunk_id=?", ["c1"])[0][0] == 78
    again = w.commit("c1", _fx.result(req, {"AAPL": full}))                   # same key set: identical
    assert again.outcome == "IDENTICAL_REDELIVERY" and again.clean
    # store level (DQ would reject this batch first): two different rows for one new key
    idents, _u = _fx.identities().resolve_all(("AAPL",), req.start_utc, req.end_utc)
    from datetime import timedelta as _td
    t = full[-1].start_utc + _td(hours=3)
    r1 = bar_row(_fx.bar("AAPL", t, c="100.50"), idents["AAPL"], "EXTENDED")
    r2 = bar_row(_fx.bar("AAPL", t, c="100.75"), idents["AAPL"], "EXTENDED")
    rep = {"status": "PASS", "report_sha256": "e" * 64, "worst_severity": "INFO"}
    q = store.commit(chunk_id="c9", run_id="w", result=_fx.result(req, {"AAPL": []}), rows=[r1, r2], report=rep)
    assert q.outcome == "CONFLICT_QUARANTINED" and q.conflicts == 1 and q.inserted == 0
    assert store.committed("c9") is None and store.counts()["bars"] == 78
    assert store.query("SELECT kind, existing_row_sha256 FROM conflicts WHERE chunk_id='c9'") == [("IN_BATCH", r1["row_sha256"])]


def test_8i_stale_complete_checkpoint_over_a_quarantined_ledger_is_not_skipped(tmp_path):
    """R4-01: a chunk's COMPLETE checkpoint survives while its ledger is quarantined afterwards (a re-check refetch
    that crashed after commit, before its own checkpoint). A plain resume must report CONFLICT from the ledger,
    without a request, and stop; it must not report SKIPPED_ALREADY_COMPLETE / COMPLETE."""
    from dataclasses import replace
    from datetime import datetime

    _r, m1, _p = _run(tmp_path, run_id="first", seed=7)
    assert m1["status"] == "COMPLETE"
    c = next(ch for ch in m1["chunks"] if ch["bars"] > 0)
    sub = replace(_fx.request(), start_utc=datetime.fromisoformat(c["start_utc"]),
                  end_utc=datetime.fromisoformat(c["end_utc"]))
    reg, _ = _fx.registry()
    store, w = _writer(tmp_path, run_id="recheck-crashed")
    q = w.commit(c["fingerprint"], _fx.provider(reg, seed=99).fetch_bars(sub))   # the state left by the crash
    assert q.outcome == "CONFLICT_QUARANTINED" and not store.committed(c["fingerprint"]).clean
    digest = store.bars_digest()
    _r2, m2, prov = _run(tmp_path, run_id="resume", seed=7)
    assert m2["status"] == "CONFLICT" and prov.calls == 0
    st = {ch["fingerprint"]: ch for ch in m2["chunks"]}
    assert st[c["fingerprint"]]["status"] == "CONFLICT"
    assert st[c["fingerprint"]]["error"] == "CONFLICT_QUARANTINED"
    assert all(ch["status"] == "SKIPPED_ALREADY_COMPLETE" for ch in m2["chunks"][:-1])  # stopped at the bad chunk
    assert m2["chunks"][-1]["fingerprint"] == c["fingerprint"]
    assert store.bars_digest() == digest


def test_8j_store_schema_ledger_members_and_conflict_kinds(tmp_path):
    """R4-02..R4-04: conflict rows say STORED or IN_BATCH; a store of another schema version is refused before any
    table is created in it; verify_integrity checks every acknowledged key set against the ledger and the bars."""
    import sqlite3

    from ml_data.ingestion.store import StoreIntegrityError

    store, w = _writer(tmp_path / "a")
    fp, res = _one_chunk(seed=7)
    _fp, other = _one_chunk(seed=99)
    w.commit(fp, res)
    w.commit(fp, other)
    assert {k for (k,) in store.query("SELECT DISTINCT kind FROM conflicts")} == {"STORED"}
    assert store.verify_integrity()["ok"]
    con = sqlite3.connect(str(store.db_path))
    con.execute("DELETE FROM chunk_members WHERE pk_json = (SELECT MIN(pk_json) FROM chunk_members)")
    con.commit()
    con.close()
    probs = store.verify_integrity()
    assert not probs["ok"] and any("members" in p for p in probs["problems"])
    # an old-schema store is refused and gains no table
    old = tmp_path / "old" / "normalized"
    old.mkdir(parents=True)
    con = sqlite3.connect(str(old / "ingestion.sqlite3"))
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("INSERT INTO meta VALUES('schema_version', 'ingestion-store-1.1.0')")
    con.commit()
    con.close()
    with pytest.raises(StoreIntegrityError):
        IngestionStore(str(tmp_path / "old"))
    con = sqlite3.connect(str(old / "ingestion.sqlite3"))
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert tables == {"meta"}


def test_8k_corrupted_chunk_members_fails_closed_without_backfill_or_overwrite(tmp_path):
    """R4-05: commit() must fail closed with StoreIntegrityError whenever an existing chunk's persisted
    chunks.bar_count differs from len(chunk_members), without inserting bars, authorizing backfill,
    altering chunk metadata, or clearing sticky conflict state."""
    import sqlite3

    from ml_data.ingestion.store import StoreIntegrityError

    req, full = _march8()

    # Intact clean ledger baseline: identical redelivery and authorized strict-superset backfill still work
    store_ok, w_ok = _writer(tmp_path / "intact")
    assert w_ok.commit("c_ok", _fx.result(req, {"AAPL": full[:76]})).outcome == "COMMITTED"
    assert w_ok.commit("c_ok", _fx.result(req, {"AAPL": full[:76]})).outcome == "IDENTICAL_REDELIVERY"
    bf_ok = w_ok.commit("c_ok", _fx.result(req, {"AAPL": full}))
    assert bf_ok.outcome == "RECHECK_BACKFILLED" and bf_ok.clean and bf_ok.inserted == 2
    assert store_ok.query("SELECT bar_count FROM chunks WHERE chunk_id='c_ok'")[0][0] == 78
    assert store_ok.verify_integrity()["ok"]

    def _corrupt(db_path, sql, params=()):
        con = sqlite3.connect(str(db_path))
        con.execute(sql, params)
        con.commit()
        con.close()

    def _assert_fail_closed(sub, initial_bars, corrupt_sql, delivery_bars, expected_status="COMMITTED"):
        st, w = _writer(tmp_path / sub)
        assert w.commit("c1", _fx.result(req, {"AAPL": initial_bars})).outcome == "COMMITTED"
        if expected_status == "CONFLICT_QUARANTINED":
            bad = list(initial_bars)
            bad[0] = _fx.bar("AAPL", initial_bars[0].start_utc, c="99.00")
            assert w.commit("c1", _fx.result(req, {"AAPL": bad})).outcome == "CONFLICT_QUARANTINED"
        _corrupt(st.db_path, corrupt_sql)
        snap_counts = st.counts()
        snap_digest = st.bars_digest()
        snap_chunk = st.query("SELECT status, bar_count, dq_report_sha256 FROM chunks WHERE chunk_id='c1'")
        with pytest.raises(StoreIntegrityError):
            w.commit("c1", _fx.result(req, {"AAPL": delivery_bars}))
        # Transaction rolled back: no new bars, deliveries, reports, raw_index rows, or chunk overwrite
        assert st.counts() == snap_counts
        assert st.bars_digest() == snap_digest
        assert st.query("SELECT status, bar_count, dq_report_sha256 FROM chunks WHERE chunk_id='c1'") == snap_chunk
        assert not st.verify_integrity()["ok"]

    # 1 & 7. Missing one member on a recheck-eligible chunk + strict-superset backfill attempt
    _assert_fail_closed(
        "miss1_bf", full[:76],
        "DELETE FROM chunk_members WHERE chunk_id='c1' AND pk_json=(SELECT MIN(pk_json) FROM chunk_members WHERE chunk_id='c1')",
        full,
    )
    # Exact R4-05 defect reproduction: delete 2 members (74 left), deliver 75-bar superset -> would downgrade bar_count 76->75
    _assert_fail_closed(
        "miss2_downgrade_bf", full[:76],
        "DELETE FROM chunk_members WHERE chunk_id='c1' AND pk_json IN (SELECT pk_json FROM chunk_members WHERE chunk_id='c1' ORDER BY pk_json LIMIT 2)",
        full[2:77],
    )
    # 2 & 8. Missing multiple members + clean redelivery attempt
    _assert_fail_closed(
        "miss_many_clean", full[:76],
        "DELETE FROM chunk_members WHERE chunk_id='c1' AND pk_json IN (SELECT pk_json FROM chunk_members WHERE chunk_id='c1' LIMIT 5)",
        full[:76],
    )
    # 3 & 7. Missing all members + backfill attempt
    _assert_fail_closed(
        "miss_all_bf", full[:76],
        "DELETE FROM chunk_members WHERE chunk_id='c1'",
        full,
    )
    # 4. bar_count inflated above actual chunk_members count + clean redelivery
    _assert_fail_closed(
        "inflated_bar_count", full[:76],
        "UPDATE chunks SET bar_count = bar_count + 1 WHERE chunk_id='c1'",
        full[:76],
    )
    # 12. Sticky conflict state remains intact on intact ledger and fails closed without clearing on corruption
    st_stick, w_stick = _writer(tmp_path / "sticky_intact")
    assert w_stick.commit("cs", _fx.result(req, {"AAPL": full[:76]})).outcome == "COMMITTED"
    bad_s = list(full[:76])
    bad_s[1] = _fx.bar("AAPL", full[1].start_utc, c="99.00")
    assert w_stick.commit("cs", _fx.result(req, {"AAPL": bad_s})).outcome == "CONFLICT_QUARANTINED"
    assert w_stick.commit("cs", _fx.result(req, {"AAPL": full[:76]})).outcome == "CONFLICT_UNRESOLVED"
    assert st_stick.query("SELECT status FROM chunks WHERE chunk_id='cs'")[0][0] == "CONFLICT_QUARANTINED"
    _assert_fail_closed(
        "sticky_corrupt", full[:76],
        "DELETE FROM chunk_members WHERE chunk_id='c1' AND pk_json=(SELECT MIN(pk_json) FROM chunk_members WHERE chunk_id='c1')",
        full[:76],
        expected_status="CONFLICT_QUARANTINED",
    )


def test_8b_conflicting_redelivery_stops_the_run_visibly(tmp_path):
    _run(tmp_path, run_id="first", seed=7)
    for p in (tmp_path / "checkpoints").glob("ckpt_*.json"):
        p.unlink()
    store = IngestionStore(str(tmp_path))
    con_before = store.counts()["conflicts"]
    # second run against a provider that now returns different prices for the same keys
    reg, clock = _fx.registry()
    prov = _fx.provider(reg, seed=99)
    run = IngestionRun(str(tmp_path), run_id="second", provider=prov, registry=reg, identities=_fx.identities(),
                       calendar_id="XNYS", code_version="t", now_fn=lambda: _fx.NOW, sleeper=clock.sleep)
    # ledger has every chunk: the run repairs checkpoints and never refetches, so nothing is overwritten
    m = run.execute(_fx.request(), chunk=timedelta(days=1))
    assert {c["status"] for c in m["chunks"]} == {"REPAIRED_FROM_LEDGER"} and prov.calls == 0
    assert store.counts()["conflicts"] == con_before


def test_9_concurrent_same_chunk_threads(tmp_path):
    store, _ = _writer(tmp_path)
    fp, res = _one_chunk()
    acks, errs = [], []

    def go(i):
        try:
            _s, w = _writer(tmp_path, run_id=f"t{i}")
            acks.append(w.commit(fp, res))
        except Exception as exc:  # pragma: no cover - surfaced by the assertion below
            errs.append(exc)
    ts = [threading.Thread(target=go, args=(i,)) for i in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errs
    assert sorted(a.outcome for a in acks) == ["COMMITTED"] + ["IDENTICAL_REDELIVERY"] * 5
    assert store.counts()["bars"] == 78 and store.counts()["chunks"] == 1 and store.counts()["conflicts"] == 0


def test_9b_concurrent_same_run_in_two_processes(tmp_path, reference_digest):
    env = {k: v for k, v in os.environ.items() if k not in ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [sys.executable, "-m", "ml_data.tests.ingestion._crash_child", str(tmp_path), "p{}", "none", "never", "1"]
    procs = [subprocess.Popen([c.format(i) for c in cmd], cwd=str(REPO), env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) for i in range(2)]
    outs = [p.communicate(timeout=300) for p in procs]
    assert all(p.returncode == 0 for p in procs), outs
    store = IngestionStore(str(tmp_path))
    assert store.bars_digest() == reference_digest and store.counts()["conflicts"] == 0
    assert store.verify_integrity()["ok"]


def test_10_partial_storage_failure_rolls_back_everything(tmp_path):
    calls = {"n": 0}

    def fail(name):
        if name == "mid_write":
            calls["n"] += 1
            raise OSError("simulated disk failure in the middle of the transaction")
    store = IngestionStore(str(tmp_path), fault_hook=fail)
    w = IngestionWriter(store, descriptor=_fx.permitted_descriptor(), run_id="f", calendar_id="XNYS",
                        identities=_fx.identities())
    fp, res = _one_chunk()
    with pytest.raises(OSError):
        w.commit(fp, res)
    clean = IngestionStore(str(tmp_path))
    assert clean.counts()["bars"] == 0 and clean.counts()["chunks"] == 0 and clean.counts()["deliveries"] == 0
    assert clean.committed(fp) is None
    # the retry succeeds and the result is identical to a clean commit
    _s, w2 = _writer(tmp_path)
    assert w2.commit(fp, res).outcome == "COMMITTED" and clean.counts()["bars"] == 78


def test_10b_failure_through_the_fetcher_does_not_advance_the_checkpoint(tmp_path, reference_digest):
    def fail(name):
        if name == "before_commit":
            raise OSError("simulated fsync failure")
    with pytest.raises(OSError):
        _run(tmp_path, run_id="failing", store_fault_hook=fail)
    assert not list((tmp_path / "checkpoints").glob("ckpt_*.json"))
    _recover_and_check(tmp_path, reference_digest)


def test_single_field_conflict_and_decimal_text_equivalence(tmp_path):
    from datetime import datetime, timezone

    store, w = _writer(tmp_path)
    req = _fx.request(start=datetime(2024, 3, 8, tzinfo=timezone.utc), end=datetime(2024, 3, 9, tzinfo=timezone.utc))
    slots = _fx.session_slots(datetime(2024, 3, 8, 14, 30, tzinfo=timezone.utc), 78)
    base = [_fx.bar("AAPL", t, c="100.50") for t in slots]
    assert w.commit("c1", _fx.result(req, {"AAPL": base})).outcome == "COMMITTED"
    same_value = [_fx.bar("AAPL", t, c="100.5") for t in slots]           # equal Decimal, different text
    a = w.commit("c1", _fx.result(req, {"AAPL": same_value}))
    assert a.outcome == "IDENTICAL_REDELIVERY" and a.conflicts == 0
    one_close = list(base)
    one_close[40] = _fx.bar("AAPL", slots[40], c="100.6")                   # only the close differs
    b = w.commit("c1", _fx.result(req, {"AAPL": one_close}))
    assert b.outcome == "CONFLICT_QUARANTINED" and b.conflicts == 1
    assert store.query("SELECT close FROM bars WHERE start_utc=?", [slots[40].isoformat()])[0][0] == "100.5"


def test_tampered_raw_envelope_is_detected_on_redelivery(tmp_path):
    from ml_data.ingestion.store import StoreIntegrityError

    store, w = _writer(tmp_path)
    fp, res = _one_chunk()
    w.commit(fp, res)
    raw = next((tmp_path / "raw").rglob("*.json"))
    raw.write_text(raw.read_text(encoding="utf-8").replace('"pages_fetched":1', '"pages_fetched":2'), encoding="utf-8")
    with pytest.raises(StoreIntegrityError):
        w.commit(fp, res)
    assert not store.verify_integrity()["ok"]


def test_small_unknown_gap_is_committed_but_listed_for_recheck(tmp_path):
    """R1-08: an UNKNOWN gap under the error ratio passes, and the manifest names the chunk for a later re-check."""
    from datetime import datetime, timezone

    _r, m, _p = _run(tmp_path, missing=[("AAPL", datetime(2024, 3, 7, 15, 0, tzinfo=timezone.utc))])
    assert m["status"] == "COMPLETE" and m["store"]["counts"]["bars"] == EXPECTED_BARS - 1
    assert len(m["dq_recheck_required"]) == 1
    assert m["dq_evidence_sources"] == [] and m["dq_evidence_sources_is_default"] is True
    assert m["storage"]["root_is_temporary"] is True
    flagged = m["dq_recheck_required"]
    # R2-04: the list is durable. A resumed run that commits nothing (all chunks skipped) still reports it.
    _r2, resumed, prov2 = _run(tmp_path, run_id="resumed")
    assert prov2.calls == 0 and resumed["dq_recheck_required"] == flagged
    # R2-02b: an explicit re-check run re-fetches only the flagged chunk, backfills the missing bar, clears the flag
    reg, clock = _fx.registry()
    prov3 = _fx.provider(reg)
    run = IngestionRun(str(tmp_path), run_id="recheck", provider=prov3, registry=reg, identities=_fx.identities(),
                       calendar_id="XNYS", code_version="t", now_fn=lambda: _fx.NOW, sleeper=clock.sleep)
    m3 = run.execute(_fx.request(), chunk=timedelta(days=1), recheck=True)
    assert m3["status"] == "COMPLETE" and prov3.calls == 1 and m3["dq_recheck_required"] == []
    assert m3["store"]["counts"]["bars"] == EXPECTED_BARS
    store = IngestionStore(str(tmp_path))
    assert store.committed(flagged[0]).outcome == "RECHECK_BACKFILLED" and store.verify_integrity()["ok"]
    _r4, clean, _p4 = _run(tmp_path / "clean")
    assert clean["dq_recheck_required"] == []
