"""Phase 1 Workstream A: offline identity adjudication over all archived SEC / exchange evidence.

Runs ``security_identity_evidence.adjudicate_symbol`` over the union of the archives (original SEC baseline,
supplemental SEC archive incl. the XOM predecessor CIK, dated exchange directory snapshot) and applies only these
evidence-based resolutions, each recorded with its document references and hashes:

* delisting class scope: a Form 25 / 25-NSE / 15-12B filed between the boundary reports fails NO_DELISTING only if its
  body shows the COMMON class was removed; a missing body keeps the check failed;
* exchange transfer: a cover-page exchange change is a transition (not a gap) only when a Form 25 removing the common
  class from the old exchange and a Form 8-A12B registering it on the new exchange are archived, and the current
  directory agrees; the listing is then effective-dated;
* issuer succession: boundary / continuity checks may come from the predecessor CIK when the successor's 8-K12B states
  a one-for-one automatic exchange of the common stock and successor registration under Rule 12g-3, same ticker and
  exchange.

The current directory snapshot is used only for CURRENT_LISTING. Writes a NEW versioned security master; the
repository master is never modified. No network access.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import security_identity_evidence as SI

UTC = timezone.utc
ADJ_VERSION = "identity-adjudication-v2"
BOUNDARY_ACTIVE_FROM = datetime(2019, 12, 31, tzinfo=UTC)     # evidenced-active point, NOT a listing date
XOM_PREDECESSOR_CIK = 34088


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _text(body: bytes) -> str:
    return re.sub(r"[\s_]+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body.decode("utf-8", "replace"))))


class MultiArchive:
    """Read-only union of evidence archives (first hit wins; each hit is hash-verified by its archive)."""

    def __init__(self, roots: Mapping[str, Path]) -> None:
        self.parts = {n: SI.EvidenceArchive(p, None, offline=True) for n, p in roots.items()}
        self.requests = 0

    def cached(self, url: str) -> Optional[bytes]:
        for a in self.parts.values():
            b = a.cached(url)
            if b is not None:
                return b
        return None

    def source_of(self, url: str) -> Optional[Dict[str, Any]]:
        for n, a in self.parts.items():
            b = a.cached(url)
            if b is not None:
                return {"archive": n, "url": url, "sha256": _sha(b)}
        return None


# the listed common-equity class under its various names (US common stock, Irish / UK ordinary shares, Canadian
# subordinate voting shares, ADSs); a removal naming any of them removes the common equity
COMMON_EQUITY_RE = re.compile(r"common (stock|shares)|ordinary shares|subordinate voting shares|american depositary", re.I)


def delisting_scope(body: bytes) -> Dict[str, Any]:
    """Which security classes a Form 25 / 25-NSE / 15 removes, and whether the common class is among them."""
    from .supplemental_sec_audit import form25_xml

    x = form25_xml(body)
    if x is not None:
        cls = x["class_of_security"] or ""
        return {"format": "XML", "classes_text": cls, "affects_common": bool(x["affects_common_stock"])}
    t = _text(body)
    m = re.search(r"\(Description of class of securities\)", t, re.I) or \
        re.search(r"\(Title of each class of securities covered by this Form\)", t, re.I)
    if not m:
        return {"format": "TEXT", "classes_text": None, "affects_common": None}
    head = t[:m.start()]
    k = max(head.lower().rfind("executive offices)"), head.lower().rfind("principal executive offices)"))
    seg = head[k + len("executive offices)"):] if k >= 0 else head[-600:]
    seg = seg.strip()
    return {"format": "TEXT", "classes_text": seg[:600], "affects_common": bool(COMMON_EQUITY_RE.search(seg))}


def _supp_items_by_accession(items: Sequence[Mapping[str, Any]]) -> Dict[str, List[Mapping[str, Any]]]:
    out: Dict[str, List[Mapping[str, Any]]] = {}
    for it in items:
        out.setdefault(str(it.get("accessionNumber")), []).append(it)
    return out


def _is_delisting_item(it: Mapping[str, Any]) -> bool:
    """A supplemental item holding a delisting body: legacy 'DELISTING*' categories and the G1 'FORM25_BODY' category."""
    cat = str(it.get("category", "")).upper()
    return "DELIST" in cat or "FORM25" in cat


def resolve_delistings(base: Dict[str, Any], multi: MultiArchive, by_acc: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
    chk = base["checks"].get("NO_DELISTING") or {}
    if chk.get("ok"):
        return
    scopes, unresolved = [], []
    for f in chk.get("delisting_filings_between") or []:
        bodies = [(it, multi.cached(it["url"])) for it in by_acc.get(f["accessionNumber"], [])]
        bodies = [(it, b) for it, b in bodies if b is not None and _is_delisting_item(it)]
        if not bodies:
            unresolved.append(f"{f['form']} {f['accessionNumber']}: body not archived")
            continue
        for it, b in bodies:
            sc = delisting_scope(b)
            scopes.append({"accession": f["accessionNumber"], "form": f["form"], "filing_date": f["filingDate"],
                           "document": it["url"], "sha256": _sha(b), **sc})
            if sc["affects_common"] is not False:
                unresolved.append(f"{f['form']} {f['accessionNumber']}: common class removed or scope unreadable")
    chk["class_scope_evidence"] = scopes
    if not unresolved and scopes:
        chk["ok"] = True
        chk["resolution"] = "ALL_IN_WINDOW_REMOVALS_ARE_NON_COMMON_CLASSES"
    else:
        chk["unresolved"] = unresolved


def resolve_transfer(base: Dict[str, Any], multi: MultiArchive, by_acc: Mapping[str, Sequence[Mapping[str, Any]]],
                     directory: Mapping[str, Mapping[str, str]]) -> Optional[Dict[str, Any]]:
    """Exchange transfer explained by an archived Form 25 (common, old exchange) + Form 8-A12B (common, new exchange)."""
    sym = base["symbol"]
    old_mic = base.get("master_mic")
    f25 = [it for its in by_acc.values() for it in its if it.get("symbol") == sym and "FORM25" in str(it.get("category"))]
    f8a = [it for its in by_acc.values() for it in its if it.get("symbol") == sym and "FORM8A12B" in str(it.get("category"))]
    if not (f25 and f8a):
        return None
    b25, b8a = multi.cached(f25[0]["url"]), multi.cached(f8a[0]["url"])
    if b25 is None or b8a is None:
        return None
    sc25 = delisting_scope(b25)
    t8a = _text(b8a)
    m = re.search(r"Common Stock.{0,80}?(The Nasdaq Stock Market LLC|New York Stock Exchange)", t8a)   # "$0.10" has a dot
    new_name = m.group(1) if m else None
    new_mic = "XNAS" if new_name and "Nasdaq" in new_name else ("XNYS" if new_name else None)
    if not (sc25["affects_common"] and new_mic and new_mic != old_mic):
        return None
    dirent = directory.get(sym) or {}
    sub = json.loads(multi.cached(SI.SEC_SUBMISSIONS_URL.format(cik=int(base["cik"]))) or b"{}")
    dates = {}
    r = sub.get("filings", {}).get("recent", {})
    for i, a in enumerate(r.get("accessionNumber") or []):
        if a in (f25[0]["accessionNumber"], f8a[0]["accessionNumber"]):
            dates[a] = r["filingDate"][i]
    d25, d8a = dates.get(f25[0]["accessionNumber"]), dates.get(f8a[0]["accessionNumber"])
    if not (d25 and d8a) or dirent.get("mic") != new_mic:
        return None
    filed = datetime.fromisoformat(max(d25, d8a)).replace(tzinfo=UTC)
    gaps = base["checks"]["CONTINUITY"].get("transitions_or_gaps") or []
    if any(datetime.fromisoformat(g[0]).replace(tzinfo=UTC) <= filed for g in gaps):
        return None                                          # a gap before the transfer filings is not explained
    from datetime import timedelta

    from zoneinfo import ZoneInfo

    ny = ZoneInfo("America/New_York")           # switch at New York midnight: the filing day's post-market stays old MIC
    switch = datetime.combine((filed + timedelta(days=1)).date(), datetime.min.time(), tzinfo=ny).astimezone(UTC)
    return {"old_mic": old_mic, "new_mic": new_mic, "form25": {"accession": f25[0]["accessionNumber"], "filing_date": d25,
                                                               "classes_text": sc25["classes_text"], "sha256": _sha(b25)},
            "form8a12b": {"accession": f8a[0]["accessionNumber"], "filing_date": d8a, "new_exchange": new_name, "sha256": _sha(b8a)},
            "effective_switch_utc": switch.isoformat(),
            "effective_switch_basis": (f"day after the Form 8-A12B / Form 25 filings ({max(d25, d8a)}); the Form 25 NYSE removal "
                                       "becomes effective by rule 10 days after filing; exchange sessions are identical, so the "
                                       "exact first Nasdaq session does not change any bar"),
            "covers_after_transfer": gaps}


def xom_succession(multi: MultiArchive, by_acc: Mapping[str, Sequence[Mapping[str, Any]]]) -> Dict[str, Any]:
    k8 = [it for its in by_acc.values() for it in its if it.get("category") == "SUCCESSOR_8K12B"]
    b = multi.cached(k8[0]["url"]) if k8 else None
    if b is None:
        return {"ok": False, "detail": "8-K12B not archived"}
    t = _text(b)
    facts = {
        "one_for_one_automatic_exchange": bool(re.search(r"automatically exchanged for one share of common stock", t, re.I)),
        "successor_registrant_rule_12g3": bool(re.search(r"successor registrant[^.]{0,80}Rule 12g-3", t, re.I)),
        "same_ticker_and_exchange": bool(re.search(r"Common Stock, par value \$0\.001 XOM New York Stock Exchange", t)),
    }
    m = re.search(r"became effective on ([A-Z][a-z]+ \d{1,2}, \d{4})", t)
    eff = datetime.strptime(m.group(1), "%B %d, %Y").replace(tzinfo=UTC) if m else None
    return {"ok": all(facts.values()) and eff is not None, "facts": facts,
            "effective_date": eff.date().isoformat() if eff else None, "document": k8[0]["url"], "sha256": _sha(b),
            "accession": k8[0]["accessionNumber"]}


def adjudicate_all(*, multi: MultiArchive, symbols: Sequence[str], master: Any,
                   supplemental_items: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    tick = multi.cached(SI.SEC_TICKERS_URL)
    lk = json.loads(tick) if tick else {"fields": [], "data": []}
    rows = [dict(zip(lk["fields"], r)) for r in lk["data"]]
    directory = SI.parse_directories(multi.cached(SI.DIRECTORY_URLS[0]), multi.cached(SI.DIRECTORY_URLS[1]))
    by_t = {s.current_ticker.upper(): s for s in master.securities.values()}
    by_acc = _supp_items_by_accession(supplemental_items)
    out: Dict[str, Any] = {}
    for sym in symbols:
        sec = by_t.get(sym)
        base = SI.adjudicate_symbol(archive=multi, sym=sym, master=sec, lookup_rows=rows, directory=directory)  # type: ignore[arg-type]
        res: Dict[str, Any] = {"resolutions": []}
        resolve_delistings(base, multi, by_acc)
        if base["checks"].get("NO_DELISTING", {}).get("resolution"):
            res["resolutions"].append("NO_DELISTING: class scope")
        tr = resolve_transfer(base, multi, by_acc, directory) if not base["checks"]["CONTINUITY"]["ok"] else None
        if tr:
            base["checks"]["CONTINUITY"].update(ok=True, resolution="EXCHANGE_TRANSFER_EXPLAINED", transfer=tr)
            ent = directory.get(sym) or {}
            base["checks"]["CURRENT_LISTING"].update(ok=ent.get("mic") == tr["new_mic"], resolution="CURRENT_MIC_AFTER_TRANSFER")
            res["transfer"] = tr
            res["resolutions"].append("CONTINUITY/CURRENT_LISTING: exchange transfer")
        if sym == "XOM":
            pred = SI.adjudicate_symbol(archive=multi, sym=sym, master=sec, lookup_rows=[{"cik": XOM_PREDECESSOR_CIK, "ticker": sym}],
                                        directory=directory)   # type: ignore[arg-type]
            succ = xom_succession(multi, by_acc)
            res["predecessor_cik_checks"] = {k: {"ok": v["ok"]} for k, v in pred["checks"].items()}
            res["succession"] = succ
            for k in ("BOUNDARY_PRE", "BOUNDARY_POST", "NO_DELISTING", "CONTINUITY", "SECURITY_CLASS"):
                if not base["checks"][k]["ok"] and pred["checks"][k]["ok"] and succ["ok"]:
                    base["checks"][k] = {**pred["checks"][k], "resolution": f"PREDECESSOR_CIK_{XOM_PREDECESSOR_CIK}"}
            res["resolutions"].append("XOM: predecessor CIK + Rule 12g-3 succession")
        failed = [k for k, v in base["checks"].items() if not v["ok"]]
        base.update(status="VERIFIED" if not failed else "UNVERIFIED", failed=failed, **res)
        out[sym] = base
    return {"adjudication_version": ADJ_VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
            "lookup_sha256": _sha(tick) if tick else None, "directory_entries": len(directory),
            "counts": {k: sum(1 for v in out.values() if v["status"] == k) for k in ("VERIFIED", "UNVERIFIED")},
            "securities": out}


def build_master(*, master: Any, adjudication: Mapping[str, Any], evidence_sha: str) -> Any:
    """New PointInTimeSecurityMaster: adjudicated-VERIFIED records become source-verified permanent identities with
    effective-dated listings; every other record is carried over unchanged (still unverified)."""
    from ..universes.security_master import ListingPeriodRecord, PointInTimeSecurityMaster, SymbolMappingRecord

    secs, listings, maps = [], [], []
    verified_ids = set()
    for iid, s in master.securities.items():
        a = adjudication["securities"].get(s.current_ticker.upper())
        if not a or a["status"] != "VERIFIED":
            secs.append(s)
            continue
        verified_ids.add(iid)
        prov = f"{ADJ_VERSION}:{evidence_sha[:16]}:CIK{int(a['cik']):010d}"
        tr = a.get("transfer")
        mic_now = tr["new_mic"] if tr else s.exchange_mic
        issuer = f"SEC_CIK:{int(a['cik']):010d}"
        secs.append(replace(s, issuer_id=issuer, exchange_mic=mic_now, listing_effective_utc=BOUNDARY_ACTIVE_FROM,
                            source_provenance=prov, source_verified=True, identity_status="VERIFIED_PERMANENT_ID"))
        if tr:
            sw = datetime.fromisoformat(tr["effective_switch_utc"])
            listings += [ListingPeriodRecord(iid, issuer, tr["old_mic"], s.security_type, iid, BOUNDARY_ACTIVE_FROM, sw,
                                             "TRANSFERRED", prov, True),
                         ListingPeriodRecord(iid, issuer, tr["new_mic"], s.security_type, iid, sw, None, "LISTED", prov, True)]
            maps += [SymbolMappingRecord(iid, s.current_ticker, tr["old_mic"], BOUNDARY_ACTIVE_FROM, sw, "INITIAL_LISTING", prov),
                     SymbolMappingRecord(iid, s.current_ticker, tr["new_mic"], sw, None, "EXCHANGE_TRANSFER", prov)]
        elif a.get("succession", {}).get("ok"):
            eff = datetime.fromisoformat(a["succession"]["effective_date"]).replace(tzinfo=UTC)
            pred_issuer = f"SEC_CIK:{XOM_PREDECESSOR_CIK:010d}"
            listings += [ListingPeriodRecord(iid, pred_issuer, mic_now, s.security_type, iid, BOUNDARY_ACTIVE_FROM, eff,
                                             "LISTED", prov + ":PREDECESSOR_ISSUER", True),
                         ListingPeriodRecord(iid, issuer, mic_now, s.security_type, iid, eff, None, "LISTED",
                                             prov + ":SUCCESSOR_ISSUER_RULE_12G3", True)]
            maps.append(SymbolMappingRecord(iid, s.current_ticker, mic_now, BOUNDARY_ACTIVE_FROM, None, "INITIAL_LISTING", prov))
        else:
            listings.append(ListingPeriodRecord(iid, issuer, mic_now, s.security_type, iid, BOUNDARY_ACTIVE_FROM, None,
                                                "LISTED", prov, True))
            maps.append(SymbolMappingRecord(iid, s.current_ticker, mic_now, BOUNDARY_ACTIVE_FROM, None, "INITIAL_LISTING", prov))
    listings += [lp for lp in master.listing_history if lp.instrument_id not in verified_ids]
    maps += [m for m in master.symbol_mappings if m.instrument_id not in verified_ids]
    return PointInTimeSecurityMaster(securities=secs, listing_history=listings, symbol_mappings=maps,
                                     universe_version=f"{master.universe_version}+{ADJ_VERSION}",
                                     has_verified_historical_listings=all(s.source_verified for s in secs))


def render(adj: Mapping[str, Any]) -> str:
    L = ["# Identity adjudication (40 pilot securities)", "",
         f"`{adj['adjudication_version']}` generated {adj['generated_at_utc']}. VERIFIED {adj['counts']['VERIFIED']}, "
         f"UNVERIFIED {adj['counts']['UNVERIFIED']}. Dimensions are reported separately; a security is VERIFIED only if "
         "every check passes. The current directory snapshot is used only for CURRENT_LISTING.", "",
         "| Symbol | CIK | Issuer | Status | Failed | Resolutions | Boundary pre / post | Annual covers | Current MIC |",
         "|---|---|---|---|---|---|---|---|---|"]
    for s, v in adj["securities"].items():
        c = v["checks"]
        ev = lambda k: ((c.get(k) or {}).get("evidence") or {}).get("filing", {})
        L.append(f"| {s} | {v.get('cik')} | {v.get('issuer_name')} | **{v['status']}** | {', '.join(v['failed']) or '-'} | "
                 f"{'; '.join(v.get('resolutions') or []) or '-'} | {ev('BOUNDARY_PRE').get('filingDate', '')} / "
                 f"{ev('BOUNDARY_POST').get('filingDate', '')} | {(c.get('CONTINUITY') or {}).get('annual_reports', 0)} | "
                 f"{((c.get('CURRENT_LISTING') or {}).get('directory_entry') or {}).get('mic')} |")
    return "\n".join(L) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Offline identity adjudication over archived SEC / exchange evidence")
    ap.add_argument("--original-archive", required=True)
    ap.add_argument("--supplemental-archive", required=True)
    ap.add_argument("--supplemental-urls", required=True)
    ap.add_argument("--directory-archive", required=True)
    ap.add_argument("--security-master-dir", default="ml_data/universes/security_master")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--extra-archive", nargs="*", default=[], help="NAME=PATH of further evidence archives (e.g. G1)")
    ap.add_argument("--symbols-manifest", default=None, help="adjudicate these members (default: the 40 pilot securities)")
    ap.add_argument("--manifest-group", default=None, help="only members of this group in --symbols-manifest")
    a = ap.parse_args(argv)
    from ..universes.security_master import load_security_master_artifacts, persist_security_master_artifacts
    from .b2_2_reclassify import check_output_dir, no_network
    from .pilot_sip import PILOT_COHORTS

    out = Path(a.output_dir)
    check_output_dir(out)
    if a.symbols_manifest:
        mem = json.loads(Path(a.symbols_manifest).read_text(encoding="utf-8"))["members"]
        syms = [m["symbol"] for m in mem if a.manifest_group is None or m.get("group") == a.manifest_group]
    else:
        syms = [*PILOT_COHORTS["cohort1"].symbols, *PILOT_COHORTS["cohort2"].symbols]
    with no_network():
        multi = MultiArchive({"original": Path(a.original_archive), "supplemental": Path(a.supplemental_archive),
                              "directory": Path(a.directory_archive),
                              **{x.split("=", 1)[0]: Path(x.split("=", 1)[1]) for x in a.extra_archive}})
        master = load_security_master_artifacts(a.security_master_dir, verify_hashes=True)
        items = json.loads(Path(a.supplemental_urls).read_text(encoding="utf-8"))["items"]
        adj = adjudicate_all(multi=multi, symbols=syms, master=master, supplemental_items=items)
        blob = json.dumps(adj, indent=2, sort_keys=True, default=str).encode("utf-8")
        new_master = build_master(master=master, adjudication=adj, evidence_sha=_sha(blob))
    out.mkdir(parents=True, exist_ok=True)
    (out / "identity_adjudication.json").write_bytes(blob + b"\n")
    (out / "IDENTITY_ADJUDICATION_REPORT.md").write_text(render(adj), encoding="utf-8")
    man = persist_security_master_artifacts(new_master, output_dir=str(out / "security_master_v3"))
    print(json.dumps({"counts": adj["counts"], "unverified": {k: v["failed"] for k, v in adj["securities"].items()
                                                              if v["status"] != "VERIFIED"},
                      "master_content_sha256": man["security_master_content_sha256"],
                      "master_verified_records": sum(1 for s in new_master.securities.values() if s.source_verified)},
                     indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
