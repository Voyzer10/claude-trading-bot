"""Compare tab API: the three paper bots side by side (display only)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import api._ml_compare as C  # noqa: E402


def _w(p: Path, rows):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def test_compare_totals_edge_days_and_cumulative(tmp_path):
    ml = tmp_path / "ml"
    _w(ml / "ml_paper_trades.jsonl", [
        {"status": "CLOSED", "exit_trading_date": "2026-12-16", "net_bps": 10.0, "baseline_net_bps": -6.0, "gross_bps": 16.0},
        {"status": "CANCELLED", "exit_trading_date": "2026-12-16", "net_bps": 99.0},
        {"status": "CLOSED", "exit_trading_date": "2026-12-17", "net_bps": -4.0, "baseline_net_bps": 2.0, "gross_bps": 2.0}])
    _w(ml / "event_h60" / "trades.jsonl", [{"date": "2026-12-17", "net_bps": 5.0, "random_net_bps": 1.0, "gross_bps": 12.0}])
    (ml / "event_h60" / "heartbeat.json").write_text(json.dumps({"utc": "2026-12-17T14:00:00Z", "status": "OK"}))
    r = C.compare(ml)
    b = {x["key"]: x for x in r["bots"]}
    assert b["paper"]["trades"] == 2 and b["paper"]["net_bps_sum"] == 6.0 and b["paper"]["edge_vs_coin_flip_bps"] == 10.0
    assert b["paper"]["win_rate"] == 0.5 and b["event"]["net_bps_avg"] == 5.0 and b["event"]["heartbeat"]["status"] == "OK"
    assert b["futures"]["trades"] == 0 and b["futures"]["net_bps_avg"] is None
    assert [d["date"] for d in r["days"]] == ["2026-12-17", "2026-12-16"]
    assert r["days"][0]["paper"]["net_bps"] == -4.0 and "futures" not in r["days"][0]
    assert r["cumulative"]["paper"] == [["2026-12-16", 10.0], ["2026-12-17", 6.0]]
    assert r["cumulative"]["event"] == [["2026-12-16", 0.0], ["2026-12-17", 5.0]] and r["broker_orders"] is False


def test_compare_with_no_ledgers(tmp_path):
    r = C.compare(tmp_path / "none")
    assert [x["trades"] for x in r["bots"]] == [0, 0, 0, 0] and r["days"] == []
