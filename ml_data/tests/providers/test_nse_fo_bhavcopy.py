"""Offline tests for ml_data.pipeline.nse_fo_bhavcopy (fake HTTP, both bhavcopy formats)."""
from __future__ import annotations

import io
import json
import zipfile
from datetime import date

import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from ml_data.pipeline import nse_fo_bhavcopy as B  # noqa: E402

OLD = ("INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,OPEN,HIGH,LOW,CLOSE,SETTLE_PR,CONTRACTS,VAL_INLAKH,OPEN_INT,"
       "CHG_IN_OI,TIMESTAMP,\n"
       "FUTIDX,NIFTY,28-Jan-2016,0,XX,7900,7950,7880,7930,7931,1000,1,2000000,500,04-JAN-2016,\n"
       "OPTIDX,NIFTY,28-Jan-2016,8000,CE,50,60,40,55,55,300,1,450000,-75,04-JAN-2016,\n"
       "OPTIDX,BANKNIFTY,28-Jan-2016,17000,PE,100,120,90,110,110,30,1,90000,30,04-JAN-2016,\n"
       "OPTSTK,RELIANCE,28-Jan-2016,1000,CE,5,6,4,5,5,3,1,900,0,04-JAN-2016,\n"
       "OPTIDX,FINNIFTY,28-Jan-2016,9000,CE,5,6,4,5,5,3,1,900,0,04-JAN-2016,\n")
NEW = ("TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,StrkPric,"
       "OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,"
       "ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4\n"
       "2024-07-10,2024-07-10,FO,NSE,IDO,1,,NIFTY,,2024-07-11,2024-07-11,24300,CE,X,80,90,70,85,85,80,24324.45,85,"
       "1500000,100,9000,1,1,F1,25,,,,,\n"
       "2024-07-10,2024-07-10,FO,NSE,IDF,2,,BANKNIFTY,,2024-07-31,2024-07-31,,,X,52000,52300,51900,52200,52200,52000,"
       "52100.1,52210,2000000,0,500,1,1,F1,15,,,,,\n"
       "2024-07-10,2024-07-10,FO,NSE,STO,3,,TCS,,2024-07-25,2024-07-25,4000,PE,X,1,1,1,1,1,1,1,1,1,1,1,1,1,F1,1,,,,,\n")


def z(text):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as f:
        f.writestr("x.csv", text)
    return b.getvalue()


def test_urls_and_order():
    d = date(2016, 1, 4)
    assert B.old_url(d).endswith("/content/historical/DERIVATIVES/2016/JAN/fo04JAN2016bhav.csv.zip")
    assert B.udiff_url(date(2024, 7, 10)).endswith("/content/fo/BhavCopy_NSE_FO_0_0_0_20240710_F_0000.csv.zip")
    assert B.urls_for(d)[0] == B.old_url(d) and B.urls_for(date(2024, 7, 10))[0].endswith("20240710_F_0000.csv.zip")


def test_parse_both_formats_keeps_only_index_rows():
    old = B.parse(OLD.encode(), date(2016, 1, 4))
    assert [(r["symbol"], r["inst"]) for r in old] == [("NIFTY", "FUT"), ("NIFTY", "CE"), ("BANKNIFTY", "PE")]
    assert old[1]["expiry"] == "2016-01-28" and old[1]["strike"] == 8000 and old[1]["oi"] == 450000
    new = B.parse(NEW.encode(), date(2024, 7, 10))
    assert [(r["symbol"], r["inst"]) for r in new] == [("NIFTY", "CE"), ("BANKNIFTY", "FUT")]
    assert new[0]["underlying"] == pytest.approx(24324.45) and new[0]["oi"] == 1500000 and new[1]["strike"] == 0


def test_holdout_refused():
    with pytest.raises(SystemExit):
        B.fetch_day(date(2026, 1, 2), lambda u: None)
    with pytest.raises(SystemExit):
        B.main(["--root", "x", "--download", "--years", "2025-2026"], get=lambda u: None, stdout=io.StringIO())


def test_download_falls_back_resumes_and_verifies(tmp_path):
    calls = []

    def get(u):
        calls.append(u)
        if "historical" in u and "JAN2016" in u and not u.endswith("01JAN2016bhav.csv.zip"):
            return z(OLD)
        return None                                   # 1 Jan and Feb+ = no file (holiday / not published)

    out = io.StringIO()
    B.main(["--root", str(tmp_path), "--download", "--years", "2016"], get=get, sleep=lambda s: None, stdout=out)
    df = pd.read_parquet(tmp_path / "india" / "fo_bhav" / "2016.parquet")
    man = json.loads((tmp_path / "india" / "manifests" / "fo_bhav" / "2016.json").read_text())
    assert man["days"] == 20 and len(df) == 3 * 20 and "2016-01-01" in man["no_file_days"]
    assert any("BhavCopy_NSE_FO" in u for u in calls)           # second format tried when the first 404s
    n = len(calls)
    B.main(["--root", str(tmp_path), "--download", "--years", "2016"], get=get, sleep=lambda s: None, stdout=out)
    assert len(calls) == n
    assert B.verify(tmp_path) == {"files_ok": 1, "hash_mismatch": 0}


def test_http_get_retries_dropped_connections():
    import http.client
    calls = []

    class R:
        def __init__(self, ok):
            self.ok = ok

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            if not self.ok:
                raise http.client.IncompleteRead(b"x", 10)
            return b"zip"

    def opener(req, timeout=30):
        calls.append(1)
        return R(len(calls) >= 3)

    assert B.http_get("https://x.test/f.zip", sleep=lambda s: None, opener=opener) == b"zip" and len(calls) == 3
    calls.clear()
    with pytest.raises(http.client.IncompleteRead):
        B.http_get("https://x.test/f.zip", sleep=lambda s: None, opener=lambda req, timeout=30: R(False))
