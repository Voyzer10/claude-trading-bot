"""Phase 1 Stage B2.5: evidence-gated explanation code PRIMARY_EXCHANGE_OPENING_PRINT_MISSING.

The code is an explanation attached to an UNRESOLVED bar, never a classification. It is assigned only when every
condition below holds, each checked from evidence (not from the generic NO_CONTEXT_BARS reason):

1. IDENTITY_VERIFIED       the record's instrument id is the security-master instrument for the symbol and listing,
                           and the security master marks that identity as source-verified (not ticker-scoped);
2. PRIMARY_LISTING_NYSE    the security master and the record both put the primary listing on XNYS;
3. FULL_SESSION_COMPLETE   the bar's evidence is a hash-verified FULL_SESSION archive with complete pagination over
                           the verified regular session;
4. OPENING_BAR             the bar is the first bar of that regular session;
5. NYSE_OPENING_PRINT_ABSENT  the bar holds prints, none reported by the NYSE participant (``N``);
6. NO_ALTERNATIVE_EVIDENCE no registry halt on the date; zero OHLC-eligible prints; eligibility rules not validated
                           (so neither a halt nor a no-trade class is supported);
7. CURRENTLY_UNRESOLVED    the bar is UNRESOLVED in the input artifact.

``build_v3`` copies the approved input artifact, adds the code to the qualifying records only, and refuses to write
anything if a requested target does not qualify. The input artifact is never modified.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

UTC = timezone.utc
REASON_CODE = "PRIMARY_EXCHANGE_OPENING_PRINT_MISSING"
B25_VERSION = "b2_5-reason-codes-v1"
NYSE_PARTICIPANT = "N"
APPROVED_TARGETS: Tuple[Tuple[str, str], ...] = (("CAT", "2022-03-08T14:30:00+00:00"), ("KO", "2022-03-08T14:30:00+00:00"))


@dataclass(frozen=True)
class Assessment:
    symbol: str
    timestamp_start_utc: str
    conditions: Dict[str, Dict[str, Any]]

    @property
    def qualifies(self) -> bool:
        return all(c["ok"] for c in self.conditions.values())

    def to_json(self) -> Dict[str, Any]:
        return {"symbol": self.symbol, "timestamp_start_utc": self.timestamp_start_utc, "qualifies": self.qualifies,
                "failed_conditions": [k for k, c in self.conditions.items() if not c["ok"]], "conditions": self.conditions}


def assess(*, record: Mapping[str, Any], security: Optional[Any], archive_ok: bool, window: Mapping[str, Any],
           session: Tuple[datetime, datetime], trades_in_bar: Sequence[Mapping[str, Any]], eligible_in_bar: int,
           rules_status: str, halt_on_date: bool) -> Assessment:
    """Pure decision from already-verified inputs (see module docstring)."""
    sym, exch = str(record["symbol"]), str(record.get("exchange"))
    bar0 = datetime.fromisoformat(str(record["timestamp_start_utc"])).astimezone(UTC)
    c: Dict[str, Dict[str, Any]] = {}
    sec_ok = (security is not None and security.instrument_id == record.get("instrument_id")
              and security.current_ticker == sym and sym in tuple(security.historical_tickers))
    c["IDENTITY_VERIFIED"] = {
        "ok": bool(sec_ok and security.source_verified and security.identity_status != "LEGACY_TICKER_SCOPED"),
        "instrument_id_matches": bool(sec_ok),
        "source_verified": getattr(security, "source_verified", None),
        "identity_status": getattr(security, "identity_status", None),
        "source_provenance": getattr(security, "source_provenance", None)}
    c["PRIMARY_LISTING_NYSE"] = {"ok": exch == "XNYS" and getattr(security, "exchange_mic", None) == "XNYS",
                                 "record_exchange": exch, "security_master_mic": getattr(security, "exchange_mic", None)}
    w_ok = (archive_ok and window.get("kind") == "FULL_SESSION" and window.get("pagination_complete") is True
            and window.get("error") is None and window.get("start_utc") == session[0].isoformat()
            and window.get("end_utc") == session[1].isoformat() and record.get("evidence_basis") == "FULL_SESSION")
    c["FULL_SESSION_COMPLETE"] = {"ok": w_ok, "archive_hashes_ok": archive_ok, "kind": window.get("kind"),
                                  "pagination_complete": window.get("pagination_complete"), "error": window.get("error"),
                                  "window": [window.get("start_utc"), window.get("end_utc")],
                                  "session": [session[0].isoformat(), session[1].isoformat()],
                                  "evidence_basis": record.get("evidence_basis")}
    c["OPENING_BAR"] = {"ok": bar0 == session[0], "bar_start_utc": bar0.isoformat()}
    xs = sorted({str(t.get("x")) for t in trades_in_bar})
    c["NYSE_OPENING_PRINT_ABSENT"] = {"ok": bool(trades_in_bar) and NYSE_PARTICIPANT not in xs,
                                      "prints_in_bar": len(trades_in_bar), "reporting_participants": xs}
    c["NO_ALTERNATIVE_EVIDENCE"] = {"ok": not halt_on_date and eligible_in_bar == 0 and rules_status != "PASSED",
                                    "registry_halt_on_date": halt_on_date, "eligible_prints_in_bar": eligible_in_bar,
                                    "rules_status": rules_status}
    c["CURRENTLY_UNRESOLVED"] = {"ok": record.get("classification") == "UNRESOLVED",
                                 "classification": record.get("classification")}
    return Assessment(sym, bar0.isoformat(), c)


def assess_artifact_records(*, input_dir: Path, fs_dir: Path, security_master_dir: Path,
                            targets: Sequence[Tuple[str, str]], halt_events: Sequence[Any]) -> List[Assessment]:
    from ..calendars.us_equity import USEquityCalendarAdapter
    from ..universes.security_master import load_security_master_artifacts
    from .b2_2_reclassify import regular_session_bounds
    from .trade_evidence import _eligible, load_archived_trades

    master = load_security_master_artifacts(str(security_master_dir), verify_hashes=True)
    by_iid = dict(master.securities)
    recs = {(r["symbol"], r["timestamp_start_utc"]): r
            for r in json.loads((input_dir / "gap_classification_detailed.b2_2.json").read_text(encoding="utf-8"))["records"]}
    rules = {x["interval_id"]: x for x in json.loads((input_dir / "rules_validation_regular_only.b2_2.json")
                                                     .read_text(encoding="utf-8"))["intervals"]}
    halt_dates = {e.trading_date for e in halt_events}
    out = []
    for key in targets:
        r = recs.get(key)
        if r is None:
            raise ValueError(f"target {key} not in the input artifact")
        cal = USEquityCalendarAdapter(calendar_id=str(r["exchange"]))
        itv = {"interval_start_ny": r["timestamp_start_ny"]}
        session = regular_session_bounds(cal, itv)
        if session is None:
            raise ValueError(f"{key}: not a verified trading day")
        meta_p = fs_dir / "trade_evidence" / f"{r['interval_id']}.v2.meta.json"
        archive_ok, window, trades = True, {}, []
        try:
            _meta, trades = load_archived_trades(meta_p, meta_p.with_name(meta_p.name.replace(".meta.json", ".json.gz")))
            import gzip
            payload = json.loads(gzip.decompress(meta_p.with_name(meta_p.name.replace(".meta.json", ".json.gz")).read_bytes()))
            w = payload["windows"][0] if len(payload.get("windows") or []) == 1 else {}
            window = {k: w.get(k) for k in ("kind", "pagination_complete", "error", "start_utc", "end_utc")}
        except (ValueError, OSError) as e:
            archive_ok, window = False, {"error": str(e)}
        b0 = datetime.fromisoformat(key[1]).astimezone(UTC)
        from .trade_evidence import parse_trade_ts_ns

        n0 = parse_trade_ts_ns(b0.isoformat().replace("+00:00", "Z"))
        in_bar = [t for t in trades if n0 <= t["ns"] < n0 + 300 * 10**9]
        out.append(assess(record=r, security=by_iid.get(r["instrument_id"]), archive_ok=archive_ok, window=window,
                          session=session, trades_in_bar=in_bar, eligible_in_bar=sum(1 for t in in_bar if _eligible(t)),
                          rules_status=str(rules.get(r["interval_id"], {}).get("status_regular_only")),
                          halt_on_date=r["trading_date"] in halt_dates))
    return out


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def build_v3(*, input_dir: Path, output_dir: Path, assessments: Sequence[Assessment]) -> Dict[str, Any]:
    """Copy the input artifact and add the code to the qualifying targets; refuses if any target does not qualify."""
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"{output_dir} already holds files")
    if any(part.lower().startswith("pilot_sip_") for part in output_dir.resolve().parts):
        raise ValueError("refusing to write inside a pilot_sip_* directory")
    failed = [a.to_json() for a in assessments if not a.qualifies]
    if failed:
        raise PermissionError(f"{len(failed)} target(s) do not meet every condition: "
                              + "; ".join(f"{f['symbol']} {f['timestamp_start_utc']}: {f['failed_conditions']}" for f in failed))
    det_p = input_dir / "gap_classification_detailed.b2_2.json"
    det = json.loads(det_p.read_text(encoding="utf-8"))
    tk = {(a.symbol, a.timestamp_start_utc): a for a in assessments}
    changed = []
    for r in det["records"]:
        a = tk.get((r["symbol"], r["timestamp_start_utc"]))
        if a is not None:
            r["evidence_details"] = {**r["evidence_details"], "reason_code": REASON_CODE,
                                     "reason_code_assessment": a.to_json()}
            changed.append({"symbol": r["symbol"], "timestamp_start_utc": r["timestamp_start_utc"],
                            "classification": r["classification"], "evidence_basis": r["evidence_basis"]})
    output_dir.mkdir(parents=True, exist_ok=True)
    for p in sorted(input_dir.iterdir()):
        if p.is_file() and p.name not in ("gap_classification_detailed.b2_2.json", "B2_2_manifest.json"):
            shutil.copyfile(p, output_dir / p.name)
    (output_dir / "gap_classification_detailed.b2_2.json").write_bytes(
        (json.dumps(det, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8"))
    manifest = {"version": B25_VERSION, "input_dir": input_dir.as_posix(),
                "input_manifest_sha256": _sha(input_dir / "B2_2_manifest.json"),
                "input_detailed_sha256": _sha(det_p), "reason_code": REASON_CODE, "changed_records": changed,
                "outputs_sha256": {p.name: _sha(p) for p in sorted(output_dir.iterdir()) if p.is_file()}}
    (output_dir / "B2_5_manifest.json").write_bytes((json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return manifest


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="B2.5 evidence-gated reason codes (offline)")
    ap.add_argument("--input-dir", required=True, help="approved artifact (cohort2_classification_b2_2_v2)")
    ap.add_argument("--full-session-dir", required=True)
    ap.add_argument("--security-master-dir", default="ml_data/universes/security_master")
    ap.add_argument("--evaluation-out", required=True, help="new file for the per-condition assessment (JSON)")
    ap.add_argument("--output-dir", default=None, help="v3 directory; written only if every target qualifies")
    a = ap.parse_args(argv)
    from .b2_2_reclassify import no_network
    from .gap_recovery import DEFAULT_OFFICIAL_HALT_EVENTS

    with no_network():
        res = assess_artifact_records(input_dir=Path(a.input_dir), fs_dir=Path(a.full_session_dir),
                                      security_master_dir=Path(a.security_master_dir), targets=APPROVED_TARGETS,
                                      halt_events=DEFAULT_OFFICIAL_HALT_EVENTS)
        ev = Path(a.evaluation_out)
        if ev.exists():
            raise FileExistsError(ev)
        ev.parent.mkdir(parents=True, exist_ok=True)
        ev.write_text(json.dumps({"version": B25_VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
                                  "assessments": [x.to_json() for x in res]}, indent=2, sort_keys=True, default=str) + "\n",
                      encoding="utf-8")
        print(json.dumps({x.symbol: {"qualifies": x.qualifies, "failed": x.to_json()["failed_conditions"]} for x in res}))
        if a.output_dir:
            print(json.dumps(build_v3(input_dir=Path(a.input_dir), output_dir=Path(a.output_dir), assessments=res),
                             indent=2)[:2000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
