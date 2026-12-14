"""End-to-end synthetic ingestion flow (sections 4, 5, 10, 12): layout, manifests, provenance, policy refusals."""
import json
from datetime import timedelta
from pathlib import Path

import pytest

from ml_data.ingestion.run import (LAYOUT_DIRS, IngestionRun, ManifestImmutableError, ManifestSecretError,
                                   verify_run_manifest, write_once_json)
from ml_data.ingestion.store import IngestionStore, StoreLocationError
from ml_data.ingestion.writer import IngestionWriter
from ml_data.providers.contracts import LicenceError
from ml_data.providers.fake import FakeBarsProvider, fake_descriptor
from ml_data.tests.ingestion import _fx


def _run(root, **kw):
    reg, clock = _fx.registry()
    prov = kw.pop("prov", None) or _fx.provider(reg)
    run = IngestionRun(str(root), run_id=kw.pop("run_id", "it1"), provider=prov, registry=reg,
                       identities=kw.pop("identities", _fx.identities()), calendar_id="XNYS", code_version="test-sha",
                       now_fn=lambda: _fx.NOW, sleeper=clock.sleep, **kw)
    return run, reg


def test_full_flow_layout_manifest_and_provenance(tmp_path):
    run, reg = _run(tmp_path)
    m = run.execute(_fx.request(symbols=("AAPL", "MSFT")), chunk=timedelta(days=2))
    assert m["status"] == "COMPLETE"
    assert {p.name for p in tmp_path.iterdir()} >= set(LAYOUT_DIRS)
    mp = tmp_path / "run_manifests" / "it1.json"
    assert verify_run_manifest(mp)
    for k in ("run_id", "status", "code_version", "module_versions", "provider", "request", "chunks", "rate_limits",
              "dq_thresholds", "quality_report_sha256s", "store", "identity_mapping_sha256", "calendar_id", "storage"):
        assert k in m, k
    assert m["provider"]["storage_rights"] == "PERMITTED" and m["storage"]["root_is_temporary"] is True
    assert m["store"]["counts"]["bars"] == 2 * 4 * 78
    assert len(list((tmp_path / "quality").glob("*.json"))) == len(m["quality_report_sha256s"])
    assert list((tmp_path / "source_metadata").glob("descriptor_*.json"))
    store = IngestionStore(str(tmp_path))
    assert store.verify_integrity()["ok"]
    # raw and normalized stay distinct: raw keeps provider text verbatim, normalized keys bars by security identity
    # rglob order is filesystem-dependent and some chunks legitimately deliver zero records, so inspect a raw file
    # that has records rather than whichever file happens to be listed first
    raws = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((tmp_path / "raw").rglob("*.json"))]
    with_records = [r for r in raws if r.get("records")]
    assert with_records, "no raw file with records was written"
    raw = with_records[0]
    assert "security_id" not in raw["records"][0]
    row = store.query("SELECT security_id, mapping_version, start_utc, open FROM bars LIMIT 1")[0]
    assert row[0].startswith("US:SEC#") and row[1] == "map-v1" and row[2].endswith("+00:00")
    assert "secret" not in mp.read_text(encoding="utf-8").lower().replace("secrets", "")


def test_storage_rights_and_location_fail_closed(tmp_path):
    reg, clock = _fx.registry()
    not_confirmed = FakeBarsProvider(descriptor=fake_descriptor(), rate_limiter=reg.limiter(_fx.budget()))
    with pytest.raises(LicenceError):
        IngestionRun(str(tmp_path), run_id="x", provider=not_confirmed, registry=reg, identities=_fx.identities(),
                     calendar_id="XNYS", code_version="t", now_fn=lambda: _fx.NOW, sleeper=clock.sleep)
    import tempfile

    outside = [Path(tempfile.gettempdir()).resolve().parent / "drv2_store_should_not_exist"]
    repo = Path(__file__).resolve().parents[3]
    if not str(repo).startswith(str(Path(tempfile.gettempdir()).resolve())):
        outside.append(repo / "local_market_data" / "should_not_exist")       # the real canonical-data area
    import shutil

    for d in outside:
        try:
            with pytest.raises(StoreLocationError):
                IngestionStore(str(d))
            assert not d.exists()
        finally:
            if d.name.endswith("should_not_exist") and d.exists():   # only if a broken build created it
                shutil.rmtree(d)


def test_owner_authorization_ref_must_name_a_decision_and_is_recorded(tmp_path):
    """R1-10: an arbitrary non-empty string no longer unlocks storage. Only temp roots are used here."""
    import tempfile

    import shutil

    outside = Path(tempfile.gettempdir()).resolve().parent / "drv2_authref_should_not_exist"
    try:
        for bad in ("x", " ", "yes", "OWNER-AUTH-2026-12-09", "OWNER-AUTH-26-12-09-abc"):
            with pytest.raises(StoreLocationError):
                IngestionStore(str(outside), owner_authorization_ref=bad)
            with pytest.raises(StoreLocationError):
                IngestionStore(str(tmp_path / "t"), owner_authorization_ref=bad)
        assert not outside.exists()
    finally:
        if outside.exists():                       # only if a broken build created it
            shutil.rmtree(outside)
    good = "OWNER-AUTH-2026-12-09-test-fixture"
    s = IngestionStore(str(tmp_path / "ok"), owner_authorization_ref=good)
    assert s.query("SELECT value FROM meta WHERE key=?", [f"owner_authorization_ref:{good}"]) == [(good,)]


def test_alpaca_descriptor_cannot_be_ingested_while_o2_is_open(tmp_path):
    from ml_data.providers.alpaca_adapter import alpaca_basic_descriptor

    store = IngestionStore(str(tmp_path))
    with pytest.raises(LicenceError):
        IngestionWriter(store, descriptor=alpaca_basic_descriptor(), run_id="a", calendar_id="XNYS",
                        identities=_fx.identities())


def test_unresolved_identity_stops_the_run_with_no_rows(tmp_path):
    run, _ = _run(tmp_path, identities=_fx.identities(("MSFT",)))
    m = run.execute(_fx.request(symbols=("AAPL",)), chunk=timedelta(days=1))
    assert m["status"] == "FAILED_DQ" and m["store"]["counts"]["bars"] == 0
    assert [c["status"] for c in m["chunks"]] == ["FAILED_DQ"]


def test_manifests_are_immutable_and_secret_free(tmp_path):
    p = tmp_path / "m.json"
    write_once_json(p, {"a": 1})
    write_once_json(p, {"a": 1})                    # identical rewrite is a no-op
    with pytest.raises(ManifestImmutableError):
        write_once_json(p, {"a": 2})
    for doc in ({"secret_key": "abcdefghijklmnopqrstu"}, {"api_key": "abcdefgh"}, {"x": "PKABCDEFGHIJKLMNOPQR"},
                {"h": "APCA-API-SECRET-KEY"}):
        with pytest.raises(ManifestSecretError):
            write_once_json(tmp_path / "s.json", doc)
    assert not (tmp_path / "s.json").exists()


def test_rerun_is_deterministic(tmp_path):
    run1, _ = _run(tmp_path / "a")
    run2, _ = _run(tmp_path / "b")
    m1 = run1.execute(_fx.request(), chunk=timedelta(days=1))
    m2 = run2.execute(_fx.request(), chunk=timedelta(days=1))
    assert m1["store"]["bars_digest"] == m2["store"]["bars_digest"]
    assert m1["quality_report_sha256s"] == m2["quality_report_sha256s"]
    strip = lambda m: {k: v for k, v in m.items() if k != "storage"}
    assert json.dumps(strip(m1), sort_keys=True) == json.dumps(strip(m2), sort_keys=True)
