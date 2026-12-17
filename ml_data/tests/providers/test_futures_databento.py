"""Offline tests for ml_data.pipeline.futures_databento (fake Databento client; no network, no key)."""
from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from ml_data.pipeline import futures_databento as F  # noqa: E402


class FakeClient:
    def __init__(self, cost=0.5):
        self.calls = []
        self.metadata = SimpleNamespace(get_cost=self._cost)
        self.timeseries = SimpleNamespace(get_range=self._range)
        self.cost = cost

    def _cost(self, **kw):
        self.calls.append(("cost", kw))
        return self.cost

    def _range(self, **kw):
        self.calls.append(("range", kw))
        with open(kw["path"], "wb") as f:
            f.write(f"{kw['symbols']}|{kw['start']}".encode())


class FakeStore:
    def __init__(self, path):
        self.path = path

    def to_df(self):
        y = int(open(self.path, "rb").read().decode().split("|")[1][:4])
        ts = pd.date_range(f"{y}-03-01 14:30", periods=5, freq="1min", tz="UTC")
        return pd.DataFrame({"rtype": 33, "publisher_id": 1, "instrument_id": [1, 1, 1, 2, 2],
                             "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10,
                             "symbol": ["ESH6"] * 3 + ["ESM6"] * 2}, index=pd.Index(ts, name="ts_event"))


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "_load_store", lambda p: FakeStore(p))
    return tmp_path / "store"


def test_estimate_only_by_default_and_never_2026(store):
    c = FakeClient()
    out = io.StringIO()
    assert F.main(["--root", str(store), "--roots", "ES,NQ", "--start-year", "2024"], stdout=out, client=c) == 0
    assert all(k == "cost" for k, _ in c.calls) and len(c.calls) == 4
    assert all(kw["end"] <= "2026-01-01" and kw["symbols"][0].endswith(".v.0") for _, kw in c.calls)
    assert "total estimate" in out.getvalue() and "$2.00" in out.getvalue()
    with pytest.raises(SystemExit, match="holdout"):
        F.main(["--root", str(store), "--end-year", "2026"], stdout=io.StringIO(), client=c)
    with pytest.raises(SystemExit):
        F.year_range(2026)


def test_download_refused_above_max_cost(store):
    c = FakeClient(cost=10.0)
    with pytest.raises(SystemExit, match="above --max-cost"):
        F.main(["--root", str(store), "--roots", "ES", "--start-year", "2025", "--download", "--max-cost", "5"],
               stdout=io.StringIO(), client=c)
    assert not any(k == "range" for k, _ in c.calls)


def test_download_writes_bars_manifest_resumes_and_verifies(store):
    c = FakeClient()
    args = ["--root", str(store), "--roots", "ES", "--start-year", "2024", "--download", "--max-cost", "5"]
    F.main(args, stdout=io.StringIO(), client=c)
    pq = store / "futures" / "bars" / "1m" / "ES" / "2025.parquet"
    b = pd.read_parquet(pq)
    assert list(b.columns) == ["ts_utc", "open", "high", "low", "close", "volume", "instrument_id", "contract"]
    m = json.loads((store / "futures" / "manifests" / "1m" / "ES_2025.json").read_text())
    assert m["rows"] == 5 and m["contracts"] == ["ESH6", "ESM6"] and m["end"] == "2026-01-01"
    n_before = sum(1 for k, _ in c.calls if k == "range")
    F.main(args, stdout=io.StringIO(), client=c)                     # resume: nothing downloaded again
    assert sum(1 for k, _ in c.calls if k == "range") == n_before == 2
    out = io.StringIO()
    F.main(["--root", str(store), "--verify"], stdout=out)
    assert json.loads(out.getvalue())["hash_mismatch"] == 0
    pq.write_bytes(b"tampered")
    out = io.StringIO()
    F.main(["--root", str(store), "--verify"], stdout=out)
    assert json.loads(out.getvalue())["hash_mismatch"] == 1


def test_rows_in_the_holdout_are_refused():
    s = SimpleNamespace(to_df=lambda: pd.DataFrame({"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0],
                                                    "volume": [1], "instrument_id": [1], "symbol": ["ESH6"]},
                                                   index=pd.Index([pd.Timestamp("2026-01-02", tz="UTC")], name="ts_event")))
    with pytest.raises(SystemExit, match="2026"):
        F.to_bars(s)


def test_repo_path_is_refused(tmp_path):
    from pathlib import Path
    repo = Path(F.__file__).resolve().parents[2]
    with pytest.raises(Exception):
        F.main(["--root", str(repo / "x")], stdout=io.StringIO(), client=FakeClient())
