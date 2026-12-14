"""Phase 1 Priority 3: Independent NASDAQ (XNAS) Calendar Provenance Archive, Reconciliation & Pilot Revalidation."""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from ..calendars.audit import audit_calendar
from ..calendars.us_equity import USEquityCalendarAdapter
from ..calendars.verified_schedules import VERIFIED_CALENDAR_SPECS
from ..charts.snapshot import build_data_snapshot
from ..charts.spec import AVAILABILITY_AS_KNOWN, ChartSpec
from ..storage.manifests import compute_file_sha256, verify_manifest
from ..storage.parquet import read_candles_parquet, win_long_path
from ..universes.security_master import load_security_master_artifacts
from .pilot_sip import PILOT_END_UTC, PILOT_START_UTC, PILOT_SYMBOLS_20, YEAR_CHUNKS
from .quality import measure_and_normalize_raw_bars
from .runner import _build_instrument_spec_version
from .storage_layers import RawProviderArchive

UTC = timezone.utc
NY_TZ = ZoneInfo("America/New_York")

XNAS_SYMBOLS_10: Tuple[str, ...] = ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "ADBE", "TSLA", "AVGO", "COST", "AMD")
XNYS_SYMBOLS_10: Tuple[str, ...] = ("JPM", "V", "MA", "UNH", "HD", "PG", "JNJ", "XOM", "WMT", "BAC")


def _atomic_write_json(path: str | Path, payload: Any) -> str:
    p = str(path)
    wp = win_long_path(p)
    os.makedirs(os.path.dirname(wp), exist_ok=True)
    tmp = f"{wp}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, wp)
    return p


def _atomic_write_text(path: str | Path, content: str) -> str:
    p = str(path)
    wp = win_long_path(p)
    os.makedirs(os.path.dirname(wp), exist_ok=True)
    tmp = f"{wp}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, wp)
    return p


def _parse_alert_html(p: Path) -> Dict[str, Any]:
    raw_bytes = p.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    txt = raw_bytes.decode("utf-8", errors="ignore")
    m_t = re.search(r"<title>(.*?)</title>", txt, re.S | re.I)
    title = re.sub(r"\s+", " ", m_t.group(1)).strip() if m_t else p.stem

    pos = txt.find("Category:")
    if pos < 0:
        pos = txt.find("What you need to know")
    if pos < 0:
        pos = txt.find("Markets Impacted:")
    chunk = txt[max(0, pos - 900):max(0, pos) + 5000] if pos >= 0 else txt[-6000:]
    clean = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<script.*?</script>", " ", chunk, flags=re.S | re.I))).strip()

    m_pub = re.search(
        r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})",
        clean,
    )
    pub_iso = ""
    if m_pub:
        try:
            pub_iso = datetime.strptime(m_pub.group(1), "%B %d, %Y").date().isoformat()
        except ValueError:
            pub_iso = ""

    slug = p.stem
    if slug.upper().startswith("ETA"):
        url = f"https://www.nasdaqtrader.com/TraderNews.aspx?id={slug}"
        src_type = "NASDAQ_EQUITY_TRADER_ALERT"
    elif slug.upper().startswith("UTP"):
        url = f"https://www.nasdaqtrader.com/TraderNews.aspx?id={slug}"
        src_type = "NASDAQ_UTP_VENDOR_ALERT"
    else:
        url = f"https://www.nasdaqtrader.com/TraderNews.aspx?id={slug}"
        src_type = "NASDAQ_TRADER_ALERT"

    is_xnas = (
        "The Nasdaq Stock Market" in clean
        or "Nasdaq U.S. equities" in clean
        or "Nasdaq will be" in clean
        or "All U.S. markets operated by Nasdaq" in clean
        or slug.upper().startswith("UTP")
    )
    return {
        "evidence_id": slug,
        "publisher": "Nasdaq, Inc. / Nasdaq Trader" if not slug.upper().startswith("UTP") else "Nasdaq UTP SIP Operating Committee",
        "title": title,
        "source_url": url,
        "source_type": src_type,
        "publication_date": pub_iso,
        "retrieved_at_utc": datetime.fromtimestamp(p.stat().st_mtime, tz=UTC).isoformat(),
        "affected_market": "The Nasdaq Stock Market (XNAS)" if is_xnas else "OTHER_NASDAQ_VENUE",
        "mime_type": "text/html",
        "byte_length": len(raw_bytes),
        "sha256": sha,
        "local_path": str(p).replace("\\", "/"),
        "snippet": clean[:500],
    }


def _extract_primary_alert_schedule_records(prov_root: Path) -> Dict[str, Any]:
    """Build complete source_evidence_manifest.json from every file in pilot_sip_calendar_provenance_v1/raw/."""
    raw_root = prov_root / "raw"
    records: List[Dict[str, Any]] = []

    # 1. Alerts (holiday, early-close, mourning, trading-hours only — ignore unrelated fee/testing notices for calendar evidence)
    keep_kw = (
        "holiday", "early clos", "closes early", "mourning", "juneteenth",
        "thanksgiving", "christmas", "new year", "independence", "good friday",
        "memorial", "labor day", "president", "martin luther", "trading schedule update",
        "new trading hours", "global trading hours schedule",
    )
    for p in sorted((raw_root / "trader_alerts").glob("*.html")):
        rec = _parse_alert_html(p)
        lt = rec["title"].lower()
        if any(k in lt for k in keep_kw) and not any(bad in lt for bad in ("fee holiday", "moment of silence", "bcp", "failover", "testing", "mwcb", "contingency")):
            records.append(rec)

    # 2. Annual calendars & holiday PDFs
    pdf_meta = {
        "2026_trading_calendar.pdf": ("2026 Trading Calendar (Nasdaq)", "https://www.nasdaq.com/trading-calendar", "2025-12-03", "2026"),
        "2027_trading_calendar.pdf": ("2027 Trading Calendar (Nasdaq)", "https://www.nasdaq.com/docs/2027-trading-calendar", "2026-11-24", "2027"),
        "holiday_trading_hours.pdf": ("U.S. Stock Market Holiday & Trading Hours Schedule (Nasdaq)", "https://www.nasdaq.com/holiday-trading-hours", "2025-11-24", "2025-2026"),
    }
    for p in sorted((raw_root / "annual_calendars").glob("*.pdf")):
        title, url, pub_d, eff = pdf_meta.get(p.name, (p.name, "https://www.nasdaq.com/market-activity/stock-market-holiday-schedule", "", ""))
        records.append({
            "evidence_id": p.stem,
            "publisher": "Nasdaq, Inc.",
            "title": title,
            "source_url": url,
            "source_type": "NASDAQ_ANNUAL_CALENDAR_PDF",
            "publication_date": pub_d,
            "effective_dates": eff,
            "retrieved_at_utc": datetime.fromtimestamp(p.stat().st_mtime, tz=UTC).isoformat(),
            "affected_market": "The Nasdaq Stock Market (XNAS)",
            "mime_type": "application/pdf",
            "byte_length": p.stat().st_size,
            "sha256": compute_file_sha256(str(p)),
            "local_path": str(p).replace("\\", "/"),
        })

    # 3. Official schedule web pages & XLS transmission specs
    page_meta = {
        "nasdaq_holiday_schedule.html": ("Nasdaq Annual Stock Market Holiday Schedule", "https://www.nasdaq.com/market-activity/stock-market-holiday-schedule", "text/html", "NASDAQ_SCHEDULE_HTML"),
        "nasdaqtrader_calendar_page.html": ("NasdaqTrader Trading Calendar Portal", "https://www.nasdaqtrader.com/trader.aspx?id=calendar", "text/html", "NASDAQ_TRADER_PORTAL_HTML"),
        "transmissionschedule_propfeeds.xls": ("Nasdaq U.S. Proprietary Equity/Derivative Data Feed Transmission Schedule", "https://www.nasdaqtrader.com/content/technicalsupport/specifications/dataproducts/transmissionschedule_propfeeds.xls", "application/vnd.ms-excel", "NASDAQ_FEED_HOURS_XLSX"),
        "GDPEarlyCloseSchedule.pdf": ("Nasdaq U.S. Early Close Transmission Schedule", "https://www.nasdaqtrader.com/content/technicalsupport/dataproducts/GDPEarlyCloseSchedule.pdf", "application/pdf", "NASDAQ_EARLY_CLOSE_SPEC_PDF"),
    }
    for p in sorted((raw_root / "official_schedule_pages").iterdir()):
        if not p.is_file() or p.name not in page_meta:
            continue
        title, url, mime, stype = page_meta[p.name]
        records.append({
            "evidence_id": p.stem,
            "publisher": "Nasdaq, Inc. / Nasdaq Trader",
            "title": title,
            "source_url": url,
            "source_type": stype,
            "publication_date": "2026-11-30",
            "retrieved_at_utc": datetime.fromtimestamp(p.stat().st_mtime, tz=UTC).isoformat(),
            "affected_market": "The Nasdaq Stock Market (XNAS)",
            "mime_type": mime,
            "byte_length": p.stat().st_size,
            "sha256": compute_file_sha256(str(p)),
            "local_path": str(p).replace("\\", "/"),
        })

    # 4. SEC & Federal Register filings for The Nasdaq Stock Market LLC
    sec_meta = {
        "sec_34_93675_SR_NASDAQ_2021_093.pdf": ("SEC Release 34-93675 (SR-NASDAQ-2021-093): General 3, Rule 1030 Holidays & Juneteenth Addition", "https://www.sec.gov/files/rules/sro/nasdaq/2021/34-93675.pdf", "2021-11-29", "application/pdf"),
        "govinfo_FR_2021_26242.pdf": ("Federal Register 2021-26242: SR-NASDAQ-2021-093 Notice of Filing & Immediate Effectiveness", "https://www.govinfo.gov/content/pkg/FR-2021-12-03/pdf/2021-26242.pdf", "2021-12-03", "application/pdf"),
        "govinfo_FR_2026_07259.pdf": ("Federal Register 2026-07259: SEC Release 34-105199 (SR-NASDAQ-2025-109) Extended Trading Hours Order", "https://www.govinfo.gov/content/pkg/FR-2026-04-15/pdf/2026-07259.pdf", "2026-04-15", "application/pdf"),
        "FR_2021-26242.json": ("Federal Register API Record 2021-26242", "https://www.federalregister.gov/api/v1/documents/2021-26242.json", "2021-12-03", "application/json"),
        "FR_2026-00416.json": ("Federal Register API Record 2026-00416", "https://www.federalregister.gov/api/v1/documents/2026-00416.json", "2026-01-13", "application/json"),
        "FR_2026-07259.json": ("Federal Register API Record 2026-07259", "https://www.federalregister.gov/api/v1/documents/2026-07259.json", "2026-04-15", "application/json"),
    }
    for p in sorted((raw_root / "sec_sro_filings").iterdir()):
        if not p.is_file() or p.name not in sec_meta:
            continue
        title, url, pub_d, mime = sec_meta[p.name]
        records.append({
            "evidence_id": p.stem,
            "publisher": "U.S. Securities and Exchange Commission / Federal Register (for The Nasdaq Stock Market LLC)",
            "title": title,
            "source_url": url,
            "source_type": "SEC_SRO_FILING",
            "publication_date": pub_d,
            "retrieved_at_utc": datetime.fromtimestamp(p.stat().st_mtime, tz=UTC).isoformat(),
            "affected_market": "The Nasdaq Stock Market (XNAS)",
            "mime_type": mime,
            "byte_length": p.stat().st_size,
            "sha256": compute_file_sha256(str(p)),
            "local_path": str(p).replace("\\", "/"),
        })

    manifest = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "evidence_count": len(records),
        "records": records,
    }
    _atomic_write_json(prov_root / "manifests" / "source_evidence_manifest.json", manifest)
    return manifest


def reconcile_and_revalidate_pilot(
    *,
    source_pilot_dir: str | Path = "pilot_sip_desktop_v1",
    source_repairs_dir: str | Path = "pilot_sip_repairs_v1",
    source_ca_dir: str | Path = "pilot_sip_corporate_actions_v1",
    provenance_dir: str | Path = "pilot_sip_calendar_provenance_v1",
    security_master_dir: str | Path = os.path.join("ml_data", "universes", "security_master"),
) -> Dict[str, Any]:
    """Build provenance manifests, verify 2019-2026 XNAS vs XNYS calendars, and revalidate pilot datasets without modifying baselines."""
    src_pilot = Path(source_pilot_dir)
    src_repairs = Path(source_repairs_dir)
    src_ca = Path(source_ca_dir)
    prov_root = Path(provenance_dir)
    for sub in ("raw/annual_calendars", "raw/trader_alerts", "raw/official_schedule_pages", "normalized", "manifests", "reports", "revalidation"):
        (prov_root / sub).mkdir(parents=True, exist_ok=True)

    # Snapshot immutable directory counts/bytes before doing anything
    def _dir_stats(root: Path) -> Tuple[int, int]:
        if not root.exists():
            return (0, 0)
        files = [p for p in root.rglob("*") if p.is_file()]
        return (sum(p.stat().st_size for p in files), len(files))

    before_stats = {
        "pilot_sip_desktop_v1": _dir_stats(src_pilot),
        "pilot_sip_repairs_v1": _dir_stats(src_repairs),
        "pilot_sip_corporate_actions_v1": _dir_stats(src_ca),
    }

    ev_manifest = _extract_primary_alert_schedule_records(prov_root)

    # 1. Normalized calendar audit (2019..2027 XNAS, 2019..2028 XNYS)
    xnas_audits = {yr: audit_calendar("nasdaq", yr) for yr in range(2019, 2028)}
    xnys_audits = {yr: audit_calendar("us_equity", yr) for yr in range(2019, 2029)}

    normalized_xnas: Dict[str, Any] = {}
    venue_diffs_2019_2026: List[Dict[str, Any]] = []
    for yr in range(2019, 2028):
        sp_nas = VERIFIED_CALENDAR_SPECS[("nasdaq", yr)]
        sp_nys = VERIFIED_CALENDAR_SPECS.get(("us_equity", yr))
        normalized_xnas[str(yr)] = sp_nas.to_dict()
        if yr <= 2026 and sp_nys is not None:
            hol_diff_nas_only = sorted(set(sp_nas.holidays) - set(sp_nys.holidays))
            hol_diff_nys_only = sorted(set(sp_nys.holidays) - set(sp_nas.holidays))
            ec_diff = {
                d: {"xnas": sp_nas.early_closes.get(d), "xnys": sp_nys.early_closes.get(d)}
                for d in sorted(set(sp_nas.early_closes) | set(sp_nys.early_closes))
                if sp_nas.early_closes.get(d) != sp_nys.early_closes.get(d)
            }
            venue_diffs_2019_2026.append({
                "year": yr,
                "holidays_identical": (not hol_diff_nas_only and not hol_diff_nys_only),
                "early_closes_identical": not ec_diff,
                "xnas_extended_early_close_et": sp_nas.sessions.get("early_close_extended"),
                "xnas_post_market_normal_et": sp_nas.sessions.get("post_market"),
                "notes": sp_nas.notes,
            })

    _atomic_write_json(prov_root / "normalized" / "xnas_schedules_2019_2027.json", {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "venue_comparison_2019_2026": venue_diffs_2019_2026,
        "years": normalized_xnas,
    })

    # 2. Validate existing 140 canonical manifests + raw SIP archives + 1h repair manifests + 10 XNAS vs 10 XNYS revalidation
    security_master = load_security_master_artifacts(str(security_master_dir), verify_hashes=True)
    raw_archive = RawProviderArchive(str(src_pilot / "raw" / "us_5m_sip"))
    cal_xnas = USEquityCalendarAdapter(calendar_id="XNAS")
    cal_xnys = USEquityCalendarAdapter(calendar_id="XNYS")

    symbol_revalidation: Dict[str, Any] = {}
    total_manifests_checked = 0
    total_repair_1h_checked = 0
    raw_bar_anomalies: List[Dict[str, Any]] = []

    for sym in PILOT_SYMBOLS_20:
        sec = next(s for s in security_master.securities.values() if s.current_ticker == sym)
        exch = sec.exchange_mic
        cal = cal_xnas if exch == "XNAS" else cal_xnys
        spec_nas_or_nys = VERIFIED_CALENDAR_SPECS[("nasdaq" if exch == "XNAS" else "us_equity", 2026)]

        yr_summaries: List[Dict[str, Any]] = []
        last_valid_candles = []
        last_can_man = None

        for yr_label, y_start, y_end in YEAR_CHUNKS:
            # Verify existing immutable canonical 5m manifest and 1h repaired manifest
            can_man_path = src_pilot / "canonical" / "manifests" / f"pilot_{sym.lower()}_{yr_label}_can_5m" / "v1.json"
            can_man = verify_manifest(str(can_man_path))
            total_manifests_checked += 1

            rep_1h_path = src_repairs / "research" / "manifests" / f"pilot_{sym.lower()}_{yr_label}_res_1h" / "v1.json"
            if rep_1h_path.is_file():
                verify_manifest(str(rep_1h_path))
                total_repair_1h_checked += 1

            # Check canonical candles against verified calendar for anomalies (bars on closed holidays, etc.)
            candles_yr = []
            for fp in can_man.file_paths:
                abs_fp = fp if os.path.isabs(fp) else fp
                candles_yr.extend(read_candles_parquet(abs_fp))
            candles_yr.sort(key=lambda c: c.timestamp_start_utc)

            holiday_bar_dates = sorted({
                c.trading_date.isoformat()
                for c in candles_yr
                if not cal.is_trading_day(c.trading_date, require_verified=True)
            })
            if holiday_bar_dates:
                raw_bar_anomalies.append({"symbol": sym, "year": yr_label, "issue": "BARS_ON_HOLIDAY", "dates": holiday_bar_dates})

            # Recompute QualityReport using verified RAW archive without touching pilot_sip_desktop_v1!
            raw_key = {
                "instrument_id": sec.instrument_id,
                "symbol": sym,
                "feed": "sip",
                "timeframe": "5m",
                "start": y_start.astimezone(UTC).isoformat(),
                "end": y_end.astimezone(UTC).isoformat(),
            }
            khash = hashlib.sha256(json.dumps(raw_key, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
            raw_meta_path = src_pilot / "raw" / "us_5m_sip" / f"{sym}_5m_sip_{khash}.meta.json"
            raw_meta = json.loads(raw_meta_path.read_text(encoding="utf-8"))
            raw_bars = raw_archive.read_raw_bars(raw_meta["raw_gz_path"], raw_meta["raw_sha256"])

            q_rep, norm_candles, _ = measure_and_normalize_raw_bars(
                raw_bars,
                instrument_id=sec.instrument_id,
                symbol=sym,
                exchange=exch,
                expected_historical_tickers=(sym,),
                calendar=cal,
                requested_start_utc=y_start,
                requested_end_utc=y_end,
                provider="alpaca",
                feed="sip",
                timeframe="5m",
                dataset_version="v1",
                adjustment_mode="RAW",
                source_snapshot_id=raw_meta["raw_sha256"][:16],
                require_verified_calendar=True,
            )
            verified_count = sum(1 for c in norm_candles if c.quality_status == "VERIFIED")
            yr_summaries.append({
                "year": yr_label,
                "raw_rows": len(raw_bars),
                "recomputed_canonical_rows": len(norm_candles),
                "verified_quality_status_rows": verified_count,
                "missing_expected_bars": q_rep.missing_expected_bars,
                "original_v1_missing_expected_bars": can_man.missing_timestamps_count,
                "missing_bars_unchanged": q_rep.missing_expected_bars == can_man.missing_timestamps_count,
                "bars_on_verified_holidays": len(holiday_bar_dates),
            })
            if yr_label == "2026":
                last_valid_candles = list(norm_candles)
                last_can_man = can_man

        # Read baseline chart manifest from pilot_sip_desktop_v1/charts/<SYM>/ (read-only!)
        base_chart_man = json.loads(next((src_pilot / "charts" / sym).glob("*manifest*.json")).read_text(encoding="utf-8"))
        # Build versioned revalidated manifest + DataSnapshot under pilot_sip_calendar_provenance_v1/revalidation/
        assert last_can_man is not None
        cal_vers = sorted({f"{c.calendar_id}:{c.calendar_version}" for c in last_valid_candles})
        reval_man = replace(last_can_man, dataset_version="v2", calendar_versions=cal_vers)
        reval_man_path = _atomic_write_json(prov_root / "revalidation" / "manifests" / f"pilot_{sym.lower()}_2026_can_5m_v2.json", reval_man.to_dict())
        vis = [replace(c, dataset_version="v2") for c in last_valid_candles if c.timestamp_end_utc <= PILOT_END_UTC][-200:]
        warm = [replace(c, dataset_version="v2") for c in last_valid_candles if c.timestamp_start_utc < vis[0].timestamp_start_utc][-400:]
        inst_spec = _build_instrument_spec_version(sec, PILOT_START_UTC)
        reval_ds = build_data_snapshot(
            instrument_id=sec.instrument_id,
            timeframe="5m",
            decision_timestamp_utc=vis[-1].timestamp_end_utc,
            availability_mode=AVAILABILITY_AS_KNOWN,
            visible_candles=vis,
            warmup_candles=warm,
            dataset_manifest=reval_man,
            instrument_spec_version=inst_spec,
            calendar=cal,
        )
        cspec = ChartSpec.create(
            instrument_id=sec.instrument_id,
            timeframe="5m",
            decision_timestamp_utc=vis[-1].timestamp_end_utc,
            data_snapshot_id=reval_ds.data_snapshot_id,
            display_timezone="America/New_York",
            allowed_sessions=("PRE_MARKET", "REGULAR", "POST_MARKET"),
            warmup_candle_count=len(warm),
        )
        reval_record = {
            "symbol": sym,
            "exchange": exch,
            "calendar_id": cal.calendar_id,
            "calendar_versions_v1": list(last_can_man.calendar_versions),
            "calendar_versions_v2": list(cal_vers),
            "revalidated_manifest_v2_path": reval_man_path.replace("\\", "/"),
            "calendar_verification_status": cal.metadata.verification_status,
            "baseline_chart_all_inputs_quality_verified": bool(base_chart_man["all_inputs_quality_verified"]),
            "revalidated_all_inputs_quality_verified": bool(reval_ds.all_inputs_quality_verified),
            "revalidated_vwap_context_issues": list(reval_ds.vwap_session_context_issues),
            "revalidated_data_snapshot_id": reval_ds.data_snapshot_id,
            "revalidated_chart_spec_hash": cspec.spec_hash(),
            "upgraded_to_verified": (not base_chart_man["all_inputs_quality_verified"]) and bool(reval_ds.all_inputs_quality_verified),
            "years": yr_summaries,
        }
        _atomic_write_json(prov_root / "revalidation" / f"{sym}_chart_quality_v2.json", reval_record)
        symbol_revalidation[sym] = reval_record
        print(f"[REVAL] {sym:<5} ({exch}) cal={cal.metadata.verification_status:<10} base_chart_ok={reval_record['baseline_chart_all_inputs_quality_verified']} -> reval_ok={reval_record['revalidated_all_inputs_quality_verified']}", flush=True)

    after_stats = {
        "pilot_sip_desktop_v1": _dir_stats(src_pilot),
        "pilot_sip_repairs_v1": _dir_stats(src_repairs),
        "pilot_sip_corporate_actions_v1": _dir_stats(src_ca),
    }

    report = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "source_evidence_count": ev_manifest["evidence_count"],
        "xnas_verified_years": xnas_audits[2026]["verified_years"],
        "xnas_unverified_years": xnas_audits[2026]["unverified_years"],
        "xnas_audits_by_year": {str(k): v for k, v in xnas_audits.items()},
        "xnys_verified_years": xnys_audits[2026]["verified_years"],
        "xnys_unverified_years": xnys_audits[2026]["unverified_years"],
        "canonical_5m_manifests_verified": total_manifests_checked,
        "repairs_1h_manifests_verified": total_repair_1h_checked,
        "raw_bar_holiday_anomalies": raw_bar_anomalies,
        "venue_comparison_2019_2026": venue_diffs_2019_2026,
        "xnas_10_all_verified_after_upgrade": all(symbol_revalidation[s]["revalidated_all_inputs_quality_verified"] for s in XNAS_SYMBOLS_10),
        "xnys_10_all_verified_unchanged": all(symbol_revalidation[s]["baseline_chart_all_inputs_quality_verified"] and symbol_revalidation[s]["revalidated_all_inputs_quality_verified"] for s in XNYS_SYMBOLS_10),
        "symbol_revalidation": symbol_revalidation,
        "preservation_checks": {
            k: {"before": before_stats[k], "after": after_stats[k], "unchanged": before_stats[k] == after_stats[k]}
            for k in before_stats
        },
    }
    _atomic_write_json(prov_root / "reports" / "nasdaq_calendar_provenance_report.json", report)

    md_lines = [
        "# Phase 1 Priority 3: NASDAQ (XNAS) Historical Calendar Provenance Report",
        "",
        f"- **Official Evidence Sources Archived:** {ev_manifest['evidence_count']} files in `pilot_sip_calendar_provenance_v1/raw/`",
        f"- **XNAS Verified Years:** {report['xnas_verified_years']}",
        f"- **XNAS Unverified Years (kept PARTIALLY_VERIFIED):** {report['xnas_unverified_years']}",
        f"- **XNYS Verified Years (Non-Regression):** {report['xnys_verified_years']}",
        f"- **Canonical 5m Manifests Verified:** {total_manifests_checked}/140 | **1h Repair Manifests Verified:** {total_repair_1h_checked}/140",
        f"- **All 10 XNAS Symbols Upgraded (`False -> True`):** {report['xnas_10_all_verified_after_upgrade']}",
        f"- **All 10 XNYS Symbols Unchanged (`True -> True`):** {report['xnys_10_all_verified_unchanged']}",
        "",
        "## XNAS Per-Year Calendar Status (2019–2027)",
        "| Year | Status | Full Holidays | Early Closes | Verdict |",
        "|---:|---|---:|---:|---|",
    ]
    for yr in range(2019, 2028):
        au = xnas_audits[yr]
        sp = VERIFIED_CALENDAR_SPECS[("nasdaq", yr)]
        verdict = "PASS" if au["verification_status"] in ("VERIFIED_OFFICIAL", "VERIFIED_OFFICIAL_WITH_UPDATES") and au["content_valid"] else "PARTIAL"
        md_lines.append(f"| {yr} | {au['verification_status']} | {len(sp.holidays)} | {len(sp.early_closes)} | {verdict} |")

    md_lines.extend([
        "",
        "## Per-Symbol Chart & Data Quality Provenance (Before vs After)",
        "| Symbol | Exchange | Baseline Verified | Revalidated Verified | VWAP Issues | Missing 5m Bars Identical |",
        "|---|---|---:|---:|---:|---:|",
    ])
    for sym in PILOT_SYMBOLS_20:
        sr = symbol_revalidation[sym]
        all_missing_eq = all(y["missing_bars_unchanged"] for y in sr["years"])
        md_lines.append(
            f"| {sym} | {sr['exchange']} | {sr['baseline_chart_all_inputs_quality_verified']} | "
            f"{sr['revalidated_all_inputs_quality_verified']} | {len(sr['revalidated_vwap_context_issues'])} | {all_missing_eq} |"
        )
    _atomic_write_text(prov_root / "reports" / "nasdaq_calendar_provenance_report.md", "\n".join(md_lines) + "\n")
    return report


if __name__ == "__main__":
    out_rep = reconcile_and_revalidate_pilot()
    print(json.dumps({
        "source_evidence_count": out_rep["source_evidence_count"],
        "xnas_verified_years": out_rep["xnas_verified_years"],
        "xnas_unverified_years": out_rep["xnas_unverified_years"],
        "canonical_5m_manifests_verified": out_rep["canonical_5m_manifests_verified"],
        "repairs_1h_manifests_verified": out_rep["repairs_1h_manifests_verified"],
        "xnas_10_all_verified_after_upgrade": out_rep["xnas_10_all_verified_after_upgrade"],
        "xnys_10_all_verified_unchanged": out_rep["xnys_10_all_verified_unchanged"],
        "raw_bar_holiday_anomalies": out_rep["raw_bar_holiday_anomalies"],
        "preservation_checks": out_rep["preservation_checks"],
    }, indent=2, sort_keys=True))
