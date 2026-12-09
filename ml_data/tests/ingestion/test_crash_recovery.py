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
    assert ack.outcome == "COMMITTED_WITH_CONFLICTS" and ack.conflicts == 78 and not ack.clean
    assert store.bars_digest() == digest            # original rows untouched
    assert store.counts()["conflicts"] == 78
    assert store.query("SELECT status FROM chunks WHERE chunk_id=?", [fp])[0][0] == "COMMITTED_WITH_CONFLICTS"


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
    assert b.outcome == "COMMITTED_WITH_CONFLICTS" and b.conflicts == 1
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
