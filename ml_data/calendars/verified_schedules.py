"""Verified, provenance-tracked production exchange calendars for NSE, NYSE, NASDAQ, CME Globex, and Crypto."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import date, time as dt_time
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from .historical_us_equity_provenance import HISTORICAL_VERIFIED_PROVENANCE, STRICT_VERIFICATION_SHA256
from .us_equity_2006_2018_tables import (
    EXCEPTIONAL_CLOSURES as _HIST_EXCEPTIONAL_CLOSURES,
    US_EQUITY_EARLY_CLOSES_2006_2018 as _HIST_EARLY_CLOSES,
    US_EQUITY_HOLIDAYS_2006_2018 as _HIST_HOLIDAYS,
)


VERIFICATION_STATUSES = frozenset({
    "VERIFIED_OFFICIAL",
    "VERIFIED_OFFICIAL_WITH_UPDATES",
    "PARTIALLY_VERIFIED",
    "UNVERIFIED",
    "SUPERSEDED",
})


@dataclass(frozen=True)
class VerifiedCalendarSpec:
    calendar_id: str
    market: str
    venue: str
    product_group: str
    timezone: str
    year: Optional[int]
    sessions: Dict[str, str]
    holidays: Tuple[str, ...]
    early_closes: Dict[str, str]
    special_sessions: Dict[str, Tuple[str, str]]
    source_url: str
    source_document_reference: str
    source_published_at: str
    retrieved_at: str
    verified_at: str
    calendar_version: str
    verification_status: str
    supersedes_version: Optional[str] = None
    notes: str = ""
    source_evidence_ids: Tuple[str, ...] = ()
    source_sha256s: Tuple[str, ...] = ()
    exceptional_closures: Tuple[Tuple[str, str], ...] = ()

    @property
    def checksum(self) -> str:
        payload = asdict(self)
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["checksum"] = self.checksum
        return d


# ------------------------------------------------------------------ NSE INDIA (Authoritative JSON source of truth)
def _load_nse_specs_from_json() -> Dict[Tuple[str, Optional[int]], VerifiedCalendarSpec]:
    from ..india.calendars import load_nse_fo_calendar_data

    doc = load_nse_fo_calendar_data()
    cal_version = str(doc.get("calendar_version") or "1.0.0")
    reg = doc.get("regular_session") or {}
    reg_str = f"{reg.get('open', '09:15')}-{reg.get('close', '15:30')}"
    specs: Dict[Tuple[str, Optional[int]], VerifiedCalendarSpec] = {}
    for yr_key, ydoc in sorted(doc["years"].items()):
        yr = int(yr_key)
        srcs = list(ydoc.get("sources") or [])
        hols = tuple(sorted(str(h["date"]) for h in (ydoc.get("trading_holidays") or [])))
        specials = {
            str(s["date"]): (str(s["open"]), str(s["close"]))
            for s in (ydoc.get("special_sessions") or [])
        }
        refs = " + ".join(f"{s.get('circular_ref')} ({s.get('publication_date')})" for s in srcs if s.get("circular_ref"))
        pub_dates = [str(s.get("publication_date")) for s in srcs if s.get("publication_date")]
        ret_dates = [str(s.get("retrieved_at_utc")) for s in srcs if s.get("retrieved_at_utc")]
        is_ver = str(ydoc.get("verification_status") or "").upper() == "VERIFIED" and bool(srcs) and bool(hols)
        specs[("india", yr)] = VerifiedCalendarSpec(
            calendar_id="XNSE",
            market="IN",
            venue="NSE",
            product_group="NIFTY_BANKNIFTY_FNO",
            timezone=str(doc.get("timezone") or "Asia/Kolkata"),
            year=yr,
            sessions={"regular": reg_str, "pre_open": "09:00-09:08"},
            holidays=hols,
            early_closes={},
            special_sessions=specials,
            source_url=str(srcs[0].get("url")) if srcs else "https://www.nseindia.com/resources/exchange-communication-holidays",
            source_document_reference=refs or "UNPUBLISHED",
            source_published_at=max(pub_dates) if pub_dates else "",
            retrieved_at=max(ret_dates) if ret_dates else "",
            verified_at=max(ret_dates) if (is_ver and ret_dates) else "",
            calendar_version=cal_version,
            verification_status="VERIFIED_OFFICIAL_WITH_UPDATES" if is_ver else "UNVERIFIED",
            supersedes_version=None,
            notes=f"Loaded from authoritative nse_fo_calendar_v1.json (v{cal_version}).",
        )
    return specs


_NSE_JSON_SPECS = _load_nse_specs_from_json()
NSE_2026_HOLIDAYS: Tuple[str, ...] = _NSE_JSON_SPECS[("india", 2026)].holidays

# ------------------------------------------------------------------ NYSE (2019..2028)
NYSE_HOLIDAYS: Dict[int, Tuple[str, ...]] = {
    2019: (
        "2019-01-01", "2019-01-21", "2019-02-18", "2019-04-19", "2019-05-27",
        "2019-07-04", "2019-09-02", "2019-11-28", "2019-12-25",
    ),
    2020: (
        "2020-01-01", "2020-01-20", "2020-02-17", "2020-04-10", "2020-05-25",
        "2020-07-03", "2020-09-07", "2020-11-26", "2020-12-25",
    ),
    2021: (
        "2021-01-01", "2021-01-18", "2021-02-15", "2021-04-02", "2021-05-31",
        "2021-07-05", "2021-09-06", "2021-11-25", "2021-12-24",
    ),
    2022: (
        "2022-01-17", "2022-02-21", "2022-04-15", "2022-05-30", "2022-06-20",
        "2022-07-04", "2022-09-05", "2022-11-24", "2022-12-26",
    ),
    2023: (
        "2023-01-02", "2023-01-16", "2023-02-20", "2023-04-07", "2023-05-29",
        "2023-06-19", "2023-07-04", "2023-09-04", "2023-11-23", "2023-12-25",
    ),
    2024: (
        "2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29", "2024-05-27",
        "2024-06-19", "2024-07-04", "2024-09-02", "2024-11-28", "2024-12-25",
    ),
    2025: (
        "2025-01-01", "2025-01-09", "2025-01-20", "2025-02-17", "2025-04-18",
        "2025-05-26", "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27",
        "2025-12-25",
    ),
    2026: (
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
        "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    ),
    2027: (
        "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
        "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    ),
    2028: (
        "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19",
        "2028-07-04", "2028-09-04", "2028-11-23", "2028-12-25",
    ),
}

NYSE_EARLY_CLOSES: Dict[int, Dict[str, str]] = {
    2019: {"2019-07-03": "13:00", "2019-11-29": "13:00", "2019-12-24": "13:00"},
    2020: {"2020-11-27": "13:00", "2020-12-24": "13:00"},
    2021: {"2021-11-26": "13:00"},
    2022: {"2022-11-25": "13:00"},
    2023: {"2023-07-03": "13:00", "2023-11-24": "13:00"},
    2024: {"2024-07-03": "13:00", "2024-11-29": "13:00", "2024-12-24": "13:00"},
    2025: {"2025-07-03": "13:00", "2025-11-28": "13:00", "2025-12-24": "13:00"},
    2026: {"2026-11-27": "13:00", "2026-12-24": "13:00"},
    2027: {"2027-11-26": "13:00"},
    2028: {"2028-07-03": "13:00", "2028-11-24": "13:00"},
}

_NYSE_PUBLISHED_AT: Dict[int, str] = {
    2019: "2018-12-04",
    2020: "2018-12-04",
    2021: "2018-12-04",
    2022: "2021-12-27",
    2023: "2022-12-21",
    2024: "2022-12-21",
    2025: "2024-12-30",  # Base 2022-12-21 + National Day of Mourning update 2024-12-30 for 2025-01-09
    2026: "2024-11-08",
    2027: "2024-11-08",
    2028: "2025-12-23",
}

# ------------------------------------------------------------------ NASDAQ / XNAS (Independently Verified 2019..2026)
NASDAQ_HOLIDAYS: Dict[int, Tuple[str, ...]] = {
    2019: (
        "2019-01-01", "2019-01-21", "2019-02-18", "2019-04-19", "2019-05-27",
        "2019-07-04", "2019-09-02", "2019-11-28", "2019-12-25",
    ),
    2020: (
        "2020-01-01", "2020-01-20", "2020-02-17", "2020-04-10", "2020-05-25",
        "2020-07-03", "2020-09-07", "2020-11-26", "2020-12-25",
    ),
    2021: (
        "2021-01-01", "2021-01-18", "2021-02-15", "2021-04-02", "2021-05-31",
        "2021-07-05", "2021-09-06", "2021-11-25", "2021-12-24",
    ),
    2022: (
        "2022-01-17", "2022-02-21", "2022-04-15", "2022-05-30", "2022-06-20",
        "2022-07-04", "2022-09-05", "2022-11-24", "2022-12-26",
    ),
    2023: (
        "2023-01-02", "2023-01-16", "2023-02-20", "2023-04-07", "2023-05-29",
        "2023-06-19", "2023-07-04", "2023-09-04", "2023-11-23", "2023-12-25",
    ),
    2024: (
        "2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29", "2024-05-27",
        "2024-06-19", "2024-07-04", "2024-09-02", "2024-11-28", "2024-12-25",
    ),
    2025: (
        "2025-01-01", "2025-01-09", "2025-01-20", "2025-02-17", "2025-04-18",
        "2025-05-26", "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27",
        "2025-12-25",
    ),
    2026: (
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
        "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    ),
    2027: (
        "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
        "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
    ),
}

NASDAQ_EARLY_CLOSES: Dict[int, Dict[str, str]] = {
    2019: {"2019-07-03": "13:00", "2019-11-29": "13:00", "2019-12-24": "13:00"},
    2020: {"2020-11-27": "13:00", "2020-12-24": "13:00"},
    2021: {"2021-11-26": "13:00"},
    2022: {"2022-11-25": "13:00"},
    2023: {"2023-07-03": "13:00", "2023-11-24": "13:00"},
    2024: {"2024-07-03": "13:00", "2024-11-29": "13:00", "2024-12-24": "13:00"},
    2025: {"2025-07-03": "13:00", "2025-11-28": "13:00", "2025-12-24": "13:00"},
    2026: {"2026-11-27": "13:00", "2026-12-24": "13:00"},
    2027: {"2027-11-26": "13:00"},
}

_NASDAQ_PROVENANCE: Dict[int, Dict[str, Any]] = {
    2019: {
        "url": "https://www.nasdaqtrader.com/TraderNews.aspx?id=ETA2019-93",
        "doc_ref": "Nasdaq Equity Trader Alerts (#2018-102, #2019-6, #2019-13, #2019-31, #2019-44, #2019-67, #2019-87, #2019-93), UTP Vendor Alert #2019-8, SEC SR-NASDAQ-2021-093 (General 3 Rule 1030), Nasdaq PropFeeds Spec",
        "published_at": "2019-12-17",
        "status": "VERIFIED_OFFICIAL",
        "evidence_ids": ("ETA2018-102", "ETA2019-6", "ETA2019-13", "ETA2019-31", "ETA2019-44", "UTP2019-08", "ETA2019-67", "ETA2019-87", "ETA2019-93", "sec_34_93675_SR_NASDAQ_2021_093", "transmissionschedule_propfeeds"),
        "sha256s": ("abeb2ea317d7c7a454ee27bc92a98d3627095841a9fc788116503c6dca239ead", "a1fd5cc6ae0472de19a20bc31c53d5187e2d0064a99e8be9c7e2592816daf4ef", "f0bd82b1c355a2cb015cf97a2012694923e3084c0396c79beda5117d8aaec2a2", "07d383dab0b4f883d0f223091db78cb2454fe223675a21370d4caa8410518ac7", "884b8c2d40272c269e490281d986f10a89b888bfdb8dcf0a126345795cd7a31e", "f3d5bcf4332adca1e3da346d41ba0e946aef8440fcc5eba2a272cf5c48d9d585", "b3081c1a9c9bfc459f6207a7b34d61a2199881b05d201484fb45e44569792628", "1fc9c9d1a814b53ba9fdcb1333516aa4c5c180082a05f35ff657f73c6a0d1b6f", "31e6bc3f8583ae422de0403d0503e4b7561efaac71ea4ffe30438e0d58151ab9", "f127490cf95e15877dfd3834f1d685887f2dfdf403a53d0988aa3bc6b06b4415", "2d71fb270100e1b1f97ef631a9eaedf1790d9aa21ecfe35f2163c780b374d119"),
        "notes": "Independently verified via 2018-2019 Nasdaq Trader Alerts + UTP2019-08 (July 3 13:00 ET early close / July 4 closed); early-close extended session ends 17:00 ET.",
    },
    2020: {
        "url": "https://www.nasdaqtrader.com/TraderNews.aspx?id=ETA2020-85",
        "doc_ref": "Nasdaq Equity Trader Alerts (#2019-93, #2020-2, #2020-5, #2020-16, #2020-27, #2020-34, #2020-51, #2020-85), UTP Vendor Alert #2020-12, Nasdaq PropFeeds Spec",
        "published_at": "2020-12-15",
        "status": "VERIFIED_OFFICIAL",
        "evidence_ids": ("ETA2019-93", "ETA2020-02", "ETA2020-5", "ETA2020-16", "ETA2020-27", "ETA2020-34", "ETA2020-51", "UTP2020-12", "ETA2020-85", "transmissionschedule_propfeeds"),
        "sha256s": ("31e6bc3f8583ae422de0403d0503e4b7561efaac71ea4ffe30438e0d58151ab9", "fd92c4c7706438d6a8a0d9ba6e8c4cdd7e8db39fe2aa273761e1cdf7d68914c2", "fefbb4912f45cdbdac9ea189296b084ceb2a444cef6a8ecdf065d88060825a90", "08fee551ea6b41e849470d3068cbcb5e3a92f9903e3d99aa00223310233314c8", "c81cdc963b7bd649f817437fb140a4f61ee60188cbf0883b709d53ae1b695b8a", "c2880407c96fea7dbfeaac41576022ea39c3200715d8ed5f7f93a31b00ad31bb", "6683eacd965eca505e649a1f8c789bb28467510fbe2c9f4e9fb36f097014af33", "1c9b672a5be9901896b27c237dd65f5a35b7dd2fc9db1391e297be2b000eac58", "8ea204c450d4083b2c6ac07c5e19d97343d10acb28ad5aaa652f4d70a897552c", "2d71fb270100e1b1f97ef631a9eaedf1790d9aa21ecfe35f2163c780b374d119"),
        "notes": "Independently verified via 2019-2020 Nasdaq Trader Alerts + UTP2020-12 (Thanksgiving Nov 26 closed / Nov 27 13:00 ET early close).",
    },
    2021: {
        "url": "https://www.nasdaqtrader.com/TraderNews.aspx?id=ETA2021-45",
        "doc_ref": "Nasdaq Equity Trader Alerts (#2020-85, #2021-3, #2021-20, #2021-34, #2021-45, #2021-46, #2021-61, #2021-91, #2021-95), UTP Vendor Alert #2021-2, SEC Release 34-93675 (SR-NASDAQ-2021-093)",
        "published_at": "2021-12-14",
        "status": "VERIFIED_OFFICIAL",
        "evidence_ids": ("ETA2020-85", "ETA2021-3", "UTP2021-02", "ETA2021-20", "ETA2021-34", "ETA2021-45", "ETA2021-46", "ETA2021-61", "ETA2021-91", "ETA2021-95", "sec_34_93675_SR_NASDAQ_2021_093"),
        "sha256s": ("8ea204c450d4083b2c6ac07c5e19d97343d10acb28ad5aaa652f4d70a897552c", "bab791411e691216cccb0b36041bbe22af75ae948c46a61e0f757fb6d8553be0", "2a6016a4cc9fd82b54b8719981ad4731207c25872917b339f720dd2df3a98e8d", "4e667158644eb27ccc3f79afc6974693913066842505bce11dda34e68f4946ae", "8d4bf0365fb974eae2155ab7ff0d8e5be2ef0f11bdbffec4e0f1db9bb1177656", "9cbe2c63e0585b094cd96d5543895f2ecc5df6558e2aab9868adb649ddac445d", "531b091e4fb95beeda57bf4f5e4e51c3e2c468e4e78d49050536f8795d8d4da9", "95e7c8fbbfa4a4673b5195b43318a9f5c819a3dc0c343d68b9a9bf6a144905c4", "96267d1628b813d97606c184a8f8239a9e94672523c2f06c99d59afbb8998dd7", "be256761fd958b53d5078f1f1610dd5505e955592ca7be56de346db7d54378b8", "f127490cf95e15877dfd3834f1d685887f2dfdf403a53d0988aa3bc6b06b4415"),
        "notes": "ETA2021-45 explicitly confirmed Juneteenth 2021-06-18 remained OPEN on Nasdaq; ETA2021-95 confirmed 2021-12-24 Christmas observed close.",
    },
    2022: {
        "url": "https://www.sec.gov/files/rules/sro/nasdaq/2021/34-93675.pdf",
        "doc_ref": "SEC Release 34-93675 (SR-NASDAQ-2021-093 Footnote 9 & General 3 Rule 1030) + Nasdaq Equity Trader Alerts (#2022-4, #2022-14, #2022-26, #2022-46, #2022-55, #2022-57, #2022-74, #2022-99, #2022-106)",
        "published_at": "2022-12-13",
        "status": "VERIFIED_OFFICIAL_WITH_UPDATES",
        "evidence_ids": ("sec_34_93675_SR_NASDAQ_2021_093", "ETA2022-4", "ETA2022-14", "ETA2022-26", "ETA2022-46", "ETA2022-55", "ETA2022-57", "ETA2022-74", "ETA2022-99", "ETA2022-106"),
        "sha256s": ("f127490cf95e15877dfd3834f1d685887f2dfdf403a53d0988aa3bc6b06b4415", "07cc133322a4f041fca72b8188f9449bac2a3e8a995288e0f8f40227f38a18d3", "f5edb23a4ecb8d69e0f79d7df83ced0061e61084ea4f65b786e56449ecde5494", "3620ae41ff28d2dcd3ed3c42b713c539ca40b62a087f08329b30c4e39800a712", "eb5e200ee682773f50bb6d3963ce8490c8b595a56121437d182708eed6898e0c", "91aa34f381e621b18efb4ed3199c39cbadc2cd0565bdf8189e3d7b4991b2f948", "d473e9ac979f448c8cb0cae27b8cb4e101a1186fd4c04abc82f0f16321e34e26", "9751c3d7e214e4b13958deae0bc42c2f45f8e53d8857cd0bcc079420a856dbe4", "db9a1ec4c7f464ab8dca4ced93c8495f48f57f1f58379de2dc56ac220613402d", "8101865952d2d0e2f5567e4567967e858fc3c4678f09f5754546a3c7c4f0e186"),
        "notes": "SR-NASDAQ-2021-093 added Juneteenth (first observed 2022-06-20) and Footnote 9 explicitly confirmed 2022-01-01 Saturday New Year's Day was NOT observed on Friday 2021-12-31.",
    },
    2023: {
        "url": "https://www.nasdaqtrader.com/TraderNews.aspx?id=ETA2023-67",
        "doc_ref": "Nasdaq Equity Trader Alerts (#2022-106, #2023-2, #2023-8, #2023-12, #2023-21, #2023-24, #2023-26, #2023-37, #2023-61, #2023-67)",
        "published_at": "2023-12-20",
        "status": "VERIFIED_OFFICIAL",
        "evidence_ids": ("ETA2022-106", "ETA2023-2", "ETA2023-8", "ETA2023-12", "ETA2023-21", "ETA2023-24", "ETA2023-26", "ETA2023-37", "ETA2023-61", "ETA2023-67"),
        "sha256s": ("8101865952d2d0e2f5567e4567967e858fc3c4678f09f5754546a3c7c4f0e186", "f3b1e4f3ec6c25289c4241d858bfd58bd1d2478b127079dc3625b31217a4f59f", "4863ec37e1dcc781cff4acb16b7135882c80875f0daa3690d006ea694171777a", "539eb8b684d3257639dee1cbf7a92949fe5494be0e7b9dca11d3d6042baf8412", "33b0489a3d9cffc3730d822bd3f39bf023678804904ff2d29be1dfbde0dc01b3", "aed5a76154f9aaa84c7c94e86a62ecc243c943ebe8228315c6fab9fdd7b00a2b", "c713cbc79e9e6061906a175507b0515c47c5ac4489da480a64d9555cc87aa1df", "50ea38534c3c0cb20697dd888bca8a5c291109638e2149851a01a467b9f6f1b9", "fe9f6aa4e875cbe1ee9da19e92640d9be2a483c974919cbd8c8b6a0bd5b70a0a", "5af0b5a6898149fd6d45bd4dd9d8a3f27e57dd6bfb7618b76d60091c42bf2ff9"),
        "notes": "All 10 holidays and 2 early closes (2023-07-03, 2023-11-24) verified via Equity Trader Alerts.",
    },
    2024: {
        "url": "https://www.nasdaqtrader.com/TraderNews.aspx?id=ETA2024-84",
        "doc_ref": "Nasdaq Equity Trader Alerts (#2023-67, #2024-2, #2024-13, #2024-18, #2024-28, #2024-33, #2024-36, #2024-49, #2024-77, #2024-84)",
        "published_at": "2024-12-12",
        "status": "VERIFIED_OFFICIAL",
        "evidence_ids": ("ETA2023-67", "ETA2024-2", "ETA2024-13", "ETA2024-18", "ETA2024-28", "ETA2024-33", "ETA2024-36", "ETA2024-49", "ETA2024-77", "ETA2024-84"),
        "sha256s": ("5af0b5a6898149fd6d45bd4dd9d8a3f27e57dd6bfb7618b76d60091c42bf2ff9", "96c0cb8b1fe9445f5010a56e3d0befdf92ad06003353375b4493952dc8c4bf09", "9963a5209508bad6b795801777415d0fa57749db640a02e49422d212e61fffaa", "eef5d06bb55d97733f659e89afc39d51247ea3a14b3fcd0b8e0193a450626dbb", "d8150f4b99bb5be8fc7df4e246463d0d1d5efacb45a199de3f2ddb12b991f6de", "8ae085b6aa0d5e23271a7ffef6d66a920e81890fc2d65a938aaa97d1b399d328", "f39c94f0bb18773d9f86d2472fb377cb0f3b4418e6a997f9a02b551e2f53e098", "2094af36aeac97ffb9ec38fc75e6097cb8e4f5f211ef14d22bd4b6cff3d7d8a1", "5df2b3d71536a5c6e4ef60788bfa422b9211ba656d2505f9bfd94bf49654dcff", "85ff29dbfc25dff9c1e1893a902c28ea87d14c9fd7bca96f6261973d63def89a"),
        "notes": "ETA2024-84 documents Nasdaq Day Session 13:00 ET early close and Nasdaq Extended Session 17:00 ET early close.",
    },
    2025: {
        "url": "https://www.nasdaqtrader.com/TraderNews.aspx?id=ETA2024-87",
        "doc_ref": "Nasdaq Equity Trader Alerts #2024-84, #2024-86 (2024-12-30: Jan 9 2025 Mourning), #2025-4..#2025-99, #2025-101 (2025-12-18: Dec 24 early 13:00/17:00 & Dec 26 OPEN)",
        "published_at": "2025-12-18",
        "status": "VERIFIED_OFFICIAL_WITH_UPDATES",
        "evidence_ids": ("ETA2024-84", "ETA2024-87", "ETA2025-4", "ETA2025-9", "ETA2025-22", "ETA2025-31", "ETA2025-35", "ETA2025-37", "ETA2025-58", "ETA2025-92", "ETA2025-99", "ETA2025-101"),
        "sha256s": ("85ff29dbfc25dff9c1e1893a902c28ea87d14c9fd7bca96f6261973d63def89a", "0df3d394117410020f8021668926b7b07b6ec4a53287faf6d1d0416734562fe1", "851e9a1b282ce4654507fc08e8f81e918a7502a690df4b469b7694f7a187e3d8", "8aaebedfc0b74a0cd735ebda4b884b926985cb1cbcb43934a36a3f6b78b18c2c", "b4cb45dd813e1340cececd972d9a59cbf5a46a657eb743fb7f9d01426f20d7e1", "75f27327d4ec0598e865420b192b06b28c4a708b93cfc1ef6eb3d6205af08bb0", "79f0536a75d415677e435133ca7282cea9b11e6587865aa6dbab538aae2b9bc6", "c48939ac758658de5adc47206fd60f2099ffa2961cce8278ec18620287f5a96e", "6015e13f9e874ed864c2e362c408865e07897d28bbe7dc4b62c29ed3193e3f6d", "39e638ba8870bab41d92e2a5158ef806076134b9d5c516ca83e56bb6a0eedd3a", "fa0a34953d683f2b4ecb91c7e9ed220a771fda1f255b78a7bd230f8ee7593b1f", "92b3c7aa4e7f491cff69445aa307d9ab6c636d3890c2a04152eb77ffe3181a3b"),
        "exceptional_closures": (("2025-01-09", "National Day of Mourning for Former President Jimmy Carter (ETA #2024-86, pub 2024-12-30)"),),
        "notes": "Includes ETA #2024-86 (Jan 9 2025 National Day of Mourning) and ETA #2025-101 affirming Dec 24 early close (13:00/17:00 ET) and Dec 26 full open.",
    },
    2026: {
        "url": "https://www.nasdaq.com/market-activity/stock-market-holiday-schedule",
        "doc_ref": "Nasdaq 2026 Trading Calendar PDF (2025-12-03), Nasdaq Holiday & Trading Hours Schedule, Equity Trader Alerts (#2025-99, #2025-103, #2026-6, #2026-17, #2026-27, #2026-29, #2026-31, #2026-69)",
        "published_at": "2025-12-03",
        "status": "VERIFIED_OFFICIAL",
        "evidence_ids": ("2026_trading_calendar", "holiday_trading_hours", "nasdaq_holiday_schedule", "ETA2025-99", "ETA2025-103", "ETA2026-6", "ETA2026-17", "ETA2026-27", "ETA2026-29", "ETA2026-31", "ETA2026-69", "transmissionschedule_propfeeds"),
        "sha256s": ("2c0caeb2513eed4990c01551fad9b0b0cd0049818ba5d561dbb61bdb017abeb8", "f48d4971fb7bcc6fa5dbab1d366b7ad181070b08546158fb31ac30988a4fe0dc", "bd8aaf4b9bbdfe222591e67f23bb50c0a2c944d797030c6ddb7be2ee5a2e101e", "fa0a34953d683f2b4ecb91c7e9ed220a771fda1f255b78a7bd230f8ee7593b1f", "fd8ce4079b7d90c57f88fd887ca895fdf76ddab6cf6776fc5d2998a05f4f8505", "754b0e599254b3b380d05cfba05749242e0ceb82498a75fea5a2d8ae2d808564", "eba5a9b796ee807453a2fb572daffee5ef6a5f098d2f2bd96d33f4196eeb5ed3", "86420077d5fb208899a6d97b13f5a3ef0e713efa51f24df9e9c56ae29fe7ead3", "e485d36a2425852dfd2093d75424c1de2e0c99c9eec54e20c4c178a5677e9a67", "c98b380c85565997e5d9e7557e51429dd7b94f7f3b977bd6f0a6012fedfbd450", "bccd16aedd1057e20972588619142b84aef78efba87a96d73caf99d987643322", "2d71fb270100e1b1f97ef631a9eaedf1790d9aa21ecfe35f2163c780b374d119"),
        "notes": "Covers full 2026 holiday schedule (10 holidays, 2026-11-27 & 2026-12-24 13:00 ET early closes). ETA2026-46 23/5 Global Trading Hours takes effect 2026-12-06 (after pilot end 2026-11-27).",
    },
    2027: {
        "url": "https://www.nasdaq.com/market-activity/stock-market-holiday-schedule",
        "doc_ref": "NASDAQ Stock Market Holiday Schedule 2027 (2027 Trading Calendar PDF archived; full special-alert review pending)",
        "published_at": "",
        "status": "PARTIALLY_VERIFIED",
        "evidence_ids": ("2027_trading_calendar",),
        "sha256s": ("9f751f5b9fdacebffbeab1c87b03d368cf92659c1fc7df2a28b3b72614a3a57b",),
        "notes": "2027 retains PARTIALLY_VERIFIED status; future years must not be auto-promoted from 2019-2026 evidence.",
    },
}

# ------------------------------------------------------------------ CME GLOBEX EQUITY INDEX FUTURES (2026, 2027)
CME_EARLY_CLOSES: Dict[int, Dict[str, str]] = {
    2026: {
        "2026-01-19": "12:00", "2026-02-16": "12:00", "2026-05-25": "12:00",
        "2026-06-19": "12:00", "2026-07-03": "12:00", "2026-09-07": "12:00",
        "2026-11-26": "12:00", "2026-11-27": "12:15", "2026-12-24": "12:15",
    },
    2027: {
        "2027-01-18": "12:00", "2027-02-15": "12:00", "2027-05-31": "12:00",
        "2027-06-18": "12:00", "2027-07-05": "12:00", "2027-09-06": "12:00",
        "2027-11-25": "12:00", "2027-11-26": "12:15",
    },
}

# ------------------------------------------------------------------ XNYS 2006-2018 / XNAS 2013-2018 (promoted 2026-12-08)
# Only years whose strict evidence verification is complete (every holiday, 13:00 early close and unscheduled closure
# supported by an archived official exchange document, SHA-256 recorded, zero contradictions). XNAS 2006-2012 stay
# fail-closed (early-close notices not archived). Evidence package: local_market_data/stage2_prep_calendar_backup_gate2c_draft_v1.
HISTORICAL_VERIFIED_YEARS: Dict[str, FrozenSet[int]] = {
    m: frozenset(y for (mk, y) in HISTORICAL_VERIFIED_PROVENANCE if mk == m) for m in ("us_equity", "nasdaq")
}
# Unscheduled same-day extension (not a scheduled session change; scheduled 09:30-16:00 bounds are kept).
_HIST_SPECIAL_SESSIONS: Dict[Tuple[str, int], Dict[str, Tuple[str, str]]] = {
    ("us_equity", 2009): {"2009-07-02": ("09:30", "16:15")},
}
_HIST_NOTES: Dict[Tuple[str, int], str] = {
    ("us_equity", 2006): "2006-12-27: unscheduled NYSE trading halt at 15:56 ET (NYSE closings history); scheduled bounds kept.",
    ("us_equity", 2009): "2009-07-02: NYSE closed at 16:15 ET to execute orders impacted by system irregularities (unscheduled); scheduled bounds kept.",
}


def _historical_spec(market: str, yr: int) -> VerifiedCalendarSpec:
    prov = HISTORICAL_VERIFIED_PROVENANCE[(market, yr)]
    is_nasdaq = market == "nasdaq"
    exc = tuple((k, v) for k, v in sorted(_HIST_EXCEPTIONAL_CLOSURES.items()) if int(k[:4]) == yr)
    return VerifiedCalendarSpec(
        calendar_id="XNAS" if is_nasdaq else "XNYS",
        market="US",
        venue="NASDAQ" if is_nasdaq else "NYSE",
        product_group="US_EQUITIES_OPTIONS",
        timezone="America/New_York",
        year=yr,
        sessions={"regular": "09:30-16:00", "early_close_regular": "09:30-13:00"},
        holidays=_HIST_HOLIDAYS[yr],
        early_closes=dict(_HIST_EARLY_CLOSES[yr]),
        special_sessions=dict(_HIST_SPECIAL_SESSIONS.get((market, yr), {})),
        source_url=prov["source_urls"][0],
        source_document_reference=(
            f"Archived official {'Nasdaq' if is_nasdaq else 'NYSE'} calendar documents ({len(prov['evidence_ids'])} sources; "
            f"strict verification sha256 {STRICT_VERIFICATION_SHA256[:16]})"
        ),
        source_published_at=prov["published_at"],
        retrieved_at="2026-12-08T00:00:00Z",
        verified_at="2026-12-08T00:00:00Z",
        calendar_version=f"{yr}.1-historical",
        verification_status="VERIFIED_OFFICIAL",
        notes=_HIST_NOTES.get((market, yr), "Promoted from strict evidence verification; owner-approved 2026-12-08."),
        source_evidence_ids=tuple(prov["evidence_ids"]),
        source_sha256s=tuple(prov["sha256s"]),
        exceptional_closures=exc,
    )


VERIFIED_CALENDAR_SPECS: Dict[Tuple[str, Optional[int]], VerifiedCalendarSpec] = {
    **{key: _historical_spec(*key) for key in sorted(HISTORICAL_VERIFIED_PROVENANCE)},
    **_NSE_JSON_SPECS,
    ("india", 2027): VerifiedCalendarSpec(
        calendar_id="XNSE",
        market="IN",
        venue="NSE",
        product_group="NIFTY_BANKNIFTY_FNO",
        timezone="Asia/Kolkata",
        year=2027,
        sessions={"regular": "09:15-15:30"},
        holidays=(),
        early_closes={},
        special_sessions={},
        source_url="https://www.nseindia.com/resources/exchange-communication-holidays",
        source_document_reference="UNPUBLISHED",
        source_published_at="",
        retrieved_at="2026-11-28T00:00:00Z",
        verified_at="",
        calendar_version="2027.0-unverified",
        verification_status="UNVERIFIED",
        notes="2027 NSE F&O trading holiday circular not yet verified; do not extrapolate 2026 dates.",
    ),
    **{
        ("us_equity", yr): VerifiedCalendarSpec(
            calendar_id="XNYS",
            market="US",
            venue="NYSE",
            product_group="US_EQUITIES_OPTIONS",
            timezone="America/New_York",
            year=yr,
            sessions={"pre_market": "04:00-09:30", "regular": "09:30-16:00", "options_late_close": "16:15", "post_market": "16:00-20:00"},
            holidays=NYSE_HOLIDAYS[yr],
            early_closes=NYSE_EARLY_CLOSES[yr],
            special_sessions={},
            source_url="https://www.nyse.com/trade/hours-calendars",
            source_document_reference=(
                f"NYSE Group Holiday & Early Closing Dates {yr} ({_NYSE_PUBLISHED_AT[yr]})"
                + (" + National Day of Mourning 2025-01-09" if yr == 2025 else "")
            ),
            source_published_at=_NYSE_PUBLISHED_AT[yr],
            retrieved_at="2026-11-30T00:00:00Z" if yr < 2026 else "2026-11-28T00:00:00Z",
            verified_at="2026-11-30T00:00:00Z" if yr < 2026 else "2026-11-28T00:00:00Z",
            calendar_version=f"{yr}.1",
            verification_status="VERIFIED_OFFICIAL_WITH_UPDATES" if yr == 2025 else "VERIFIED_OFFICIAL",
        )
        for yr in range(2019, 2029)
    },
    **{
        ("nasdaq", yr): VerifiedCalendarSpec(
            calendar_id="XNAS",
            market="US",
            venue="NASDAQ",
            product_group="US_EQUITIES_OPTIONS",
            timezone="America/New_York",
            year=yr,
            sessions={
                "pre_market": "04:00-09:30",
                "regular": "09:30-16:00",
                "post_market": "16:00-20:00",
                "early_close_regular": "09:30-13:00",
                "early_close_extended": "13:00-17:00",
            },
            holidays=NASDAQ_HOLIDAYS[yr],
            early_closes=NASDAQ_EARLY_CLOSES[yr],
            special_sessions={},
            source_url=_NASDAQ_PROVENANCE[yr]["url"],
            source_document_reference=_NASDAQ_PROVENANCE[yr]["doc_ref"],
            source_published_at=_NASDAQ_PROVENANCE[yr]["published_at"],
            retrieved_at="2026-11-30T17:35:00Z" if yr <= 2026 else "2026-11-28T00:00:00Z",
            verified_at="2026-11-30T17:40:00Z" if yr <= 2026 else "",
            calendar_version=f"{yr}.1",
            verification_status=_NASDAQ_PROVENANCE[yr]["status"],
            notes=_NASDAQ_PROVENANCE[yr]["notes"],
            source_evidence_ids=_NASDAQ_PROVENANCE[yr]["evidence_ids"],
            source_sha256s=_NASDAQ_PROVENANCE[yr]["sha256s"],
            exceptional_closures=_NASDAQ_PROVENANCE[yr].get("exceptional_closures", ()),
        )
        for yr in range(2019, 2028)
    },
    **{
        ("us_futures", yr): VerifiedCalendarSpec(
            calendar_id="XCME_GLOBEX",
            market="US",
            venue="CME",
            product_group="ES_MES_NQ_MNQ_YM_MYM_RTY_M2K",
            timezone="America/Chicago",
            year=yr,
            sessions={"globex": "Sun 17:00 - Fri 16:00 CT", "maintenance_break": "16:00-17:00 CT", "rth": "08:30-15:00 CT"},
            holidays=("2026-01-01", "2026-04-03", "2026-12-25") if yr == 2026 else ("2027-01-01", "2027-03-26", "2027-12-24"),
            early_closes=CME_EARLY_CLOSES[yr] if yr == 2026 else {},
            special_sessions={},
            source_url="https://www.cmegroup.com/trading-hours.html",
            source_document_reference=f"CME Globex Equity Index Futures Schedule {yr}",
            source_published_at="2025-12-01" if yr == 2026 else "",
            retrieved_at="2026-11-28T00:00:00Z",
            verified_at="2026-11-28T00:00:00Z" if yr == 2026 else "",
            calendar_version=f"{yr}.1",
            verification_status="VERIFIED_OFFICIAL" if yr == 2026 else "PARTIALLY_VERIFIED",
            notes="CME holiday early-close times are subject to final exchange notices ~2 weeks prior to each holiday.",
        )
        for yr in (2026, 2027)
    },
    ("crypto", None): VerifiedCalendarSpec(
        calendar_id="CRYPTO_24_7",
        market="CRYPTO",
        venue="GLOBAL_24_7",
        product_group="SPOT_AND_PERPETUALS",
        timezone="UTC",
        year=None,
        sessions={"continuous": "00:00-24:00 UTC"},
        holidays=(),
        early_closes={},
        special_sessions={},
        source_url="https://docs.coindcx.com/",
        source_document_reference="24/7 Continuous UTC Crypto Schedule",
        source_published_at="2026-01-01",
        retrieved_at="2026-11-28T00:00:00Z",
        verified_at="2026-11-28T00:00:00Z",
        calendar_version="2026.1",
        verification_status="VERIFIED_OFFICIAL",
        notes="Tracks maintenance, suspension, delisting, and stale feeds rather than weekly exchange closures.",
    ),
}


def build_verified_nse_calendar():
    from ..india.config import NSECalendar
    return NSECalendar.official()


def build_verified_us_equity_calendar(calendar_id: str = "XNYS"):
    from ..us.config import USCalendar
    is_nasdaq = calendar_id.strip().upper() == "XNAS"
    if is_nasdaq:
        years = tuple(range(2019, 2028))
        hist = tuple(sorted(HISTORICAL_VERIFIED_YEARS["nasdaq"]))
        hols = frozenset(date.fromisoformat(d) for y in years for d in NASDAQ_HOLIDAYS[y])
        hols |= frozenset(date.fromisoformat(d) for y in hist for d in _HIST_HOLIDAYS[y])
        ec = {
            date.fromisoformat(d): dt_time.fromisoformat(t)
            for y in years
            for d, t in NASDAQ_EARLY_CLOSES[y].items()
        }
        ec.update({date.fromisoformat(d): dt_time.fromisoformat(t) for y in hist for d, t in _HIST_EARLY_CLOSES[y].items()})
        # Independently verified 2019-2026 via NasdaqTrader alerts, Nasdaq PDFs/pages & SEC SR-NASDAQ-2021-093; 2027 remains PARTIALLY_VERIFIED.
        # 2013-2018 promoted 2026-12-08 from archived Nasdaq trader alerts / calendar pages (strict evidence verification).
        ver_years = frozenset(range(2019, 2027)) | frozenset(hist)
        return USCalendar(holidays=hols, early_closes=ec, verified_years=ver_years)

    years = tuple(range(2019, 2029))
    hist = tuple(sorted(HISTORICAL_VERIFIED_YEARS["us_equity"]))
    hols = frozenset(date.fromisoformat(d) for y in years for d in NYSE_HOLIDAYS[y])
    hols |= frozenset(date.fromisoformat(d) for y in hist for d in _HIST_HOLIDAYS[y])
    ec = {
        date.fromisoformat(d): dt_time.fromisoformat(t)
        for y in years
        for d, t in NYSE_EARLY_CLOSES[y].items()
    }
    ec.update({date.fromisoformat(d): dt_time.fromisoformat(t) for y in hist for d, t in _HIST_EARLY_CLOSES[y].items()})
    # 2006-2018 promoted 2026-12-08 from archived NYSE / ICE documents (strict evidence verification).
    return USCalendar(holidays=hols, early_closes=ec, verified_years=frozenset(years) | frozenset(hist))


def build_verified_cme_globex_calendar():
    from ..futures.config import CMEGlobexCalendar
    hols = frozenset(
        date.fromisoformat(d)
        for y in (2026, 2027)
        for d in VERIFIED_CALENDAR_SPECS[("us_futures", y)].holidays
    )
    ec = {date.fromisoformat(d): dt_time.fromisoformat(t) for d, t in CME_EARLY_CLOSES[2026].items()}
    return CMEGlobexCalendar(holidays=hols, early_closes=ec, verified_years=frozenset({2026}))
