"""Task 3 downloader: plan, persistence, resume and failure isolation with a mocked provider (no network)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from ml_data.pipeline import final55_download as F

UTC = timezone.utc
V4 = Path("local_market_data/phase1_closure_v1/security_master_v4")
pytestmark = pytest.mark.skipif(not (V4 / "security_master_v4_manifest.json").is_file(), reason="security_master_v4 not present")


def test_plan_is_lifecycle_aware_and_restricts_spy_to_raw() -> None:
    p = F.plan(V4)
    assert p["instruments"] == 55 and p["raw_only"] == ["SPY"] and set(p["identity_pending"]) == {"BLK", "META", "RTX", "QQQ"}
    by = {r["symbol"]: r for r in p["plan"]}
    assert by["RIVN"]["segments"][0][2].startswith("2021-11-08") and len(by["RIVN"]["segments"]) == 6   # no pre-listing chunk
    assert [s[1] for s in by["GM"]["segments"] if s[0].startswith("v2_gm_2026")] == ["XNYS", "XNAS"]      # in-year transfer


def _bars(start: datetime, n: int) -> List[Dict[str, Any]]:
    out = []
    t = start
    while len(out) < n:
        if t.weekday() < 5 and t.hour == 15:                       # 10:00-11:00 ET (EST) regular bars only
            out.append({"S": "COIN", "t": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "o": 100, "h": 101, "l": 99, "c": 100.5,
                        "v": 1000, "n": 10, "vw": 100.2})
        t += timedelta(minutes=5)
    return out


class FakeIngestor:
    calls: List[str] = []
    fail_year = "2023"

    def __init__(self, **kw: Any) -> None:
        pass

    def fetch_instrument_5m(self, sec: Any, *, symbol_mappings: Any, start_utc: datetime, end_utc: datetime, **kw: Any) -> Any:
        FakeIngestor.calls.append(f"{sec.current_ticker}:{start_utc.date()}")
        if str(start_utc.year) == FakeIngestor.fail_year:
            raise RuntimeError("HTTP 500 after retries")
        bars = _bars(start_utc, 6)
        return SimpleNamespace(pagination_complete=True, pages_fetched=1, request_ids=("r",), page_tokens=(),
                               response_status=200, raw_bars=tuple(bars), raw_pages=({"page_index": 1, "bars": bars},),
                               status="RETRIEVED", error_message=None)


def test_download_persists_resumes_and_isolates_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ml_data.pipeline import ingestion, runner

    monkeypatch.setattr(runner, "build_default_alpaca_client", lambda: object())
    monkeypatch.setattr(ingestion, "verify_sip_entitlement", lambda *a, **k: SimpleNamespace(entitled=True, status="VERIFIED"))
    monkeypatch.setattr(ingestion, "AlpacaHistoricalIngestor", FakeIngestor)
    out = tmp_path / "final55"
    s = F.download(master_v4_dir=V4, output_root=out, rps=3.0, dotenv=str(tmp_path / "none.env"), symbols=["COIN"], log=lambda m: None)
    st = {r["segment"]: r["state"] for r in s["results"]}
    assert st["v2_coin_2023"] == "FAILED" and s["unresolved"] == ["v2_coin_2023"]
    assert sum(1 for v in st.values() if v == "ARCHIVED_THIS_RUN") == 5                  # other segments continued
    FakeIngestor.calls.clear()
    FakeIngestor.fail_year = "none"
    s2 = F.download(master_v4_dir=V4, output_root=out, rps=3.0, dotenv=str(tmp_path / "none.env"), symbols=["COIN"], log=lambda m: None)
    assert FakeIngestor.calls == ["COIN:2023-01-01"]                                    # only the failed segment re-fetched
    assert not s2["unresolved"] and sum(1 for r in s2["results"] if r["state"] == "REUSED_VERIFIED") == 5


def test_refuses_pilot_directories(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="pilot_sip_"):
        F.download(master_v4_dir=V4, output_root=tmp_path / "pilot_sip_desktop_v1" / "x", rps=1, dotenv="x")
