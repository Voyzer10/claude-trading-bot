"""Offline tests for ml_data.pipeline.kite_india (fake HTTP; no network, no keys)."""
from __future__ import annotations

import io
import json
import urllib.parse
from datetime import date, datetime, timedelta

import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from ml_data.pipeline import kite_india as K  # noqa: E402

NFO_CSV = ("instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,"
           "instrument_type,segment,exchange\n"
           "111,1,NIFTY26DECFUT,NIFTY,0,2026-12-29,0,0.1,75,FUT,NFO-FUT,NFO\n"
           "112,2,NIFTY27JANFUT,NIFTY,0,2027-01-27,0,0.1,75,FUT,NFO-FUT,NFO\n"
           "221,3,BANKNIFTY26DECFUT,BANKNIFTY,0,2026-12-29,0,0.2,35,FUT,NFO-FUT,NFO\n")


class Resp:
    def __init__(self, text):
        self.text = text

    def read(self):
        return self.text.encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    def __init__(self):
        self.reqs = []

    def __call__(self, req, timeout=60):
        u = urllib.parse.urlparse(req.full_url)
        self.reqs.append((req.get_method(), u.path, dict(urllib.parse.parse_qsl(u.query)), req.data))
        if u.path == "/session/token":
            return Resp(json.dumps({"status": "success", "data": {"access_token": "AT"}}))
        if u.path == "/instruments/NFO":
            return Resp(NFO_CSV)
        q = dict(urllib.parse.parse_qsl(u.query))
        a = datetime.strptime(q["from"][:10], "%Y-%m-%d").date()
        b = datetime.strptime(q["to"][:10], "%Y-%m-%d").date()
        candles = []
        d = a
        while d <= b:
            if d.weekday() < 5:
                if u.path.endswith("minute"):
                    step = 5 if u.path.endswith("/5minute") else 1
                    for m in (0, 1, 2):
                        candles.append([f"{d}T09:{15 + m * step:02d}:00+0530", 100, 101, 99, 100.5, 0])
                else:
                    candles.append([f"{d}T00:00:00+0530", 100, 101, 99, 100.5, 10, 5])
            d += timedelta(days=1)
        return Resp(json.dumps({"status": "success", "data": {"candles": candles}}))


def kite(opener=None):
    return K.Kite("key", "tok", opener=opener or FakeOpener(), sleep=lambda s: None)


def test_blocks_anything_but_data_endpoints():
    k = kite()
    for m, p in [("POST", "/orders/regular"), ("GET", "/portfolio/positions"), ("DELETE", "/session/token"),
                 ("GET", "/instruments/historical/1/minute/extra")]:
        with pytest.raises(K.KiteError, match="blocked"):
            k.call(m, p)
    assert k._open.reqs == []


def test_holdout_is_refused():
    k = kite()
    with pytest.raises(SystemExit):
        k.candles(256265, "minute", datetime(2025, 12, 20), datetime(2026, 1, 2))
    with pytest.raises(SystemExit):
        K.main(["--root", "x", "--download", "--years", "2025-2026"], kite=k, stdout=io.StringIO())


def test_chunks_cover_range_within_limit():
    ch = list(K.chunks(date(2020, 1, 1), date(2020, 12, 31), 60))
    assert ch[0][0] == date(2020, 1, 1) and ch[-1][1] == date(2020, 12, 31)
    assert all((b - a).days + 1 <= 60 for a, b in ch)
    assert all(ch[i + 1][0] == ch[i][1] + timedelta(days=1) for i in range(len(ch) - 1))


def test_request_token_parsing():
    assert K.request_token_from("http://127.0.0.1/?request_token=abc123XYZ&action=login&status=success") \
        == "abc123XYZ"
    assert K.request_token_from("abcdef1234") == "abcdef1234"
    assert K.request_token_from("not a token!") is None


def test_login_checksum_and_token_in_memory():
    op = FakeOpener()
    k = K.Kite("key", opener=op, sleep=lambda s: None)
    k.login("secret", "rt")
    import hashlib
    body = dict(urllib.parse.parse_qsl(op.reqs[0][3].decode()))
    assert body["checksum"] == hashlib.sha256(b"keyrtsecret").hexdigest()
    assert k.access_token == "AT"


def test_download_writes_parquet_manifest_and_resumes(tmp_path):
    op = FakeOpener()
    k = kite(op)
    out = io.StringIO()
    K.main(["--root", str(tmp_path), "--download", "--years", "2016"], kite=k, stdout=out)
    p = tmp_path / "india" / "bars" / "5m" / "NIFTY" / "2016.parquet"
    df = pd.read_parquet(p)
    assert len(df) == 3 * 261 and str(df["ts"].dt.tz) == "Asia/Kolkata"
    assert df["ts"].is_monotonic_increasing and df["ts"].dt.year.eq(2016).all()
    five = [r for r in op.reqs if r[1].endswith("/5minute")]
    assert len(five) == 2 * 4                 # 5m by default: 366 days / 100 -> 4 chunks, two symbols
    assert not [r for r in op.reqs if r[1].endswith("/minute")]
    fut = pd.read_parquet(tmp_path / "india" / "bars" / "1d_fut" / "NIFTY.parquet")
    assert "oi" in fut.columns and fut["ts"].dt.year.min() == 2015 and fut["ts"].dt.year.max() == 2025
    day_reqs = [r for r in op.reqs if r[1].endswith("/day")]
    assert {r[1] for r in day_reqs} == {"/instruments/historical/111/day", "/instruments/historical/221/day"}
    assert all(r[2]["continuous"] == "1" and r[2]["oi"] == "1" for r in day_reqs)
    assert K.verify(tmp_path) == {"files_ok": 4, "hash_mismatch": 0}
    n = len(op.reqs)
    K.main(["--root", str(tmp_path), "--download", "--years", "2016", "--no-futures"], kite=k, stdout=out)
    assert len(op.reqs) == n                  # resumed: nothing fetched again
    p.write_bytes(b"x")
    assert K.verify(tmp_path)["hash_mismatch"] == 1


def test_probe_reports_days(tmp_path):
    out = io.StringIO()
    K.main(["--root", str(tmp_path), "--probe", "--years", "2015-2016", "--symbols", "NIFTY"], kite=kite(),
           stdout=out)
    assert "NIFTY 2015" in out.getvalue() and "'days': 5" in out.getvalue()


def test_no_secret_printed(monkeypatch, tmp_path):
    out = io.StringIO()
    answers = iter(["MYKEY", "MYSECRET", "http://127.0.0.1/?request_token=RT12345678&status=success"])
    monkeypatch.setattr(K.Kite, "login", lambda self, s, rt: setattr(self, "access_token", "AT"))
    k = K.connect(out, prompt=lambda msg: next(answers))
    assert k.access_token == "AT"
    assert "MYSECRET" not in out.getvalue() and "RT12345678" not in out.getvalue()


def test_one_minute_still_available(tmp_path):
    op = FakeOpener()
    K.main(["--root", str(tmp_path), "--download", "--years", "2016", "--no-futures", "--symbols", "NIFTY",
            "--tf", "1m"], kite=kite(op), stdout=io.StringIO())
    assert len([r for r in op.reqs if r[1].endswith("/minute")]) == 7     # 60-day chunks
    assert (tmp_path / "india" / "bars" / "1m" / "NIFTY" / "2016.parquet").exists()
    assert K.verify(tmp_path) == {"files_ok": 1, "hash_mismatch": 0}
