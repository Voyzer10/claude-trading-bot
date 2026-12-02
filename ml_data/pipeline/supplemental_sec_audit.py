"""Read-only audit of a supplemental SEC evidence archive against its URL manifest (Phase 1 identity remediation).

Recomputes every hash, reconciles manifest URLs with archive keys, re-validates each body with the type-aware
validator and checks the document's actual form / content against the manifest category. Writes NEW report files only;
never fetches, never modifies the archive.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from . import security_identity_evidence as SI

UTC = timezone.utc
AUDIT_VERSION = "supplemental-sec-archive-audit-v1"
DELISTING_FORMS = SI.FORM_FAMILIES["DELISTING"]


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _cover_symbols(body: bytes) -> List[str]:
    p = SI._TableParser()
    p.feed(body.decode("utf-8", errors="replace"))
    out: List[str] = []
    for row in p.rows:
        if row and "trading symbol" in row[0].lower():
            out += [v.strip().upper() for v in row[1:] if v.strip()]
    return out


def _xml_form(body: bytes) -> Optional[str]:
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None
    for el in root.iter():
        tag = el.tag.split("}")[-1].lower()
        txt = (el.text or "").strip()
        if tag in ("submissiontype", "formtype", "documenttype") and txt:
            return txt
    return None


def form25_xml(body: bytes) -> Optional[Dict[str, Any]]:
    """Fields of an EDGAR Form 25 XML (root ``notificationOfRemoval``), or None if the body is not one."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None
    if root.tag.split("}")[-1] != "notificationOfRemoval":
        return None
    t = lambda path: (root.findtext(path) or "").strip() or None
    cls = t("descriptionClassSecurity")
    return {"schema_version": t("schemaVersion"), "exchange_cik": t("exchange/cik"), "exchange_name": t("exchange/entityName"),
            "issuer_cik": t("issuer/cik"), "issuer_name": t("issuer/entityName"), "file_number": t("issuer/fileNumber"),
            "class_of_security": cls, "rule_provision": t("ruleProvision"), "signature_date": t("signatureData/signatureDate"),
            "affects_common_stock": bool(cls and "common" in cls.lower() and "preferred" not in cls.lower())}


def check_content(item: Mapping[str, Any], body: bytes) -> Dict[str, Any]:
    """Actual document identity vs the manifest category."""
    cat = str(item["category"]).upper()
    sym = str(item["symbol"]).upper()
    et = SI._edgar_type(body.strip())
    res: Dict[str, Any] = {"edgar_type": et}
    if cat.endswith("_COVER"):
        syms = _cover_symbols(body)
        res.update({"kind": "XBRL_COVER_REPORT", "cover_trading_symbols": syms,
                    "ok": et == "XML" and sym in syms,
                    "detail": "cover report lists the symbol" if sym in syms else "symbol not on cover"})
    elif cat.endswith("_FILINGSUMMARY"):
        try:
            root = ET.fromstring(body)
            res.update({"kind": "FILING_SUMMARY", "ok": root.tag == "FilingSummary", "root": root.tag})
        except ET.ParseError as e:
            res.update({"kind": "FILING_SUMMARY", "ok": False, "detail": str(e)})
    elif "8K12B" in cat:
        res.update({"kind": "FORM_8-K12B", "ok": bool(et and et.upper().startswith("8-K12B"))})
    elif "8A" in cat.replace("-", ""):
        res.update({"kind": "FORM_8-A_FAMILY", "ok": bool(et and et.upper().startswith("8-A"))})
    elif "DELISTING" in cat or "FORM25" in cat:
        form = et if et else _xml_form(body)
        res.update({"kind": "DELISTING_FAMILY", "form": form,
                    "ok": bool(form and any(form.upper().startswith(f) for f in DELISTING_FORMS))})
        if not res["ok"] and not et:
            n25 = form25_xml(body)
            if n25 is not None:                  # EDGAR Form 25 XML schema (root notificationOfRemoval)
                same_issuer = n25["issuer_cik"] is not None and int(n25["issuer_cik"]) == int(str(item.get("cik") or 0))
                res.update({"form": "25 (XML notificationOfRemoval " + str(n25["schema_version"]) + ")",
                            "form25": n25, "ok": same_issuer,
                            "detail": "issuer CIK matches the manifest" if same_issuer else "issuer CIK differs from the manifest"})
        if res.get("form25") is None and et:
            res["affects_common_stock"] = None   # HTML bodies: class not parsed here
    else:
        res.update({"kind": "UNMAPPED_CATEGORY", "ok": False, "detail": f"no content rule for category {cat}"})
    return res


def audit(*, archive_dir: Path, manifest_path: Path, pre_resume_snapshot: Optional[Path] = None,
          snapshot_root: Optional[Path] = None, baseline_dir: Optional[Path] = None) -> Dict[str, Any]:
    raw = archive_dir / "raw"
    man = json.loads(manifest_path.read_text(encoding="utf-8"))
    items = man["items"]
    urls = [i["url"] for i in items]
    key = lambda u: _sha(u.encode("utf-8"))[:32]
    bins = {p.name[:-4] for p in raw.glob("*.bin")}
    metas = {p.name[:-len(".meta.json")] for p in raw.glob("*.meta.json")}
    others = sorted(p.name for p in raw.iterdir() if not p.name.endswith((".bin", ".meta.json")))
    expected_keys = {key(u): u for u in urls}
    prev: Dict[str, str] = {}
    if pre_resume_snapshot is not None and snapshot_root is not None:
        rel_raw = raw.resolve().relative_to(snapshot_root.resolve()).as_posix()
        for line in pre_resume_snapshot.read_text(encoding="utf-8").splitlines():
            sha, rel = line.split(" ", 1)
            rel = rel.strip().lstrip("*").lstrip("./")
            if rel.startswith(rel_raw + "/") and rel.endswith(".bin"):
                prev[rel.rsplit("/", 1)[-1][:-4]] = sha
    rows: List[Dict[str, Any]] = []
    for n, it in enumerate(items):
        u, k = it["url"], key(it["url"])
        row: Dict[str, Any] = {"index": n, "symbol": it["symbol"], "category": it["category"], "document": it["document"],
                               "accession": it.get("accessionNumber"), "url": u, "key": k}
        bp, mp = raw / f"{k}.bin", raw / f"{k}.meta.json"
        if not (bp.is_file() and mp.is_file()):
            rows.append({**row, "status": "MISSING", "ok": False})
            continue
        meta = json.loads(mp.read_text(encoding="utf-8"))
        body = bp.read_bytes()
        acc_ok = str(it.get("accessionNumber", "")).replace("-", "") in u
        cik_ok = f"/data/{int(str(it.get('cik', '0')))}/" in u
        try:
            datetime.fromisoformat(str(meta.get("retrieved_at_utc")))
            ts_ok = True
        except ValueError:
            ts_ok = False
        try:
            val = SI.validate_response(u, body, meta.get("content_type"), SI.expected_forms_for_item(it))
            val_ok, val_err = True, None
        except SI.ResponseValidationError as e:
            val, val_ok, val_err = {}, False, str(e)
        content = check_content(it, body)
        row.update({"sha256": _sha(body), "meta_sha256": meta.get("sha256"), "bytes": len(body), "meta_bytes": meta.get("bytes"),
                    "meta_url": meta.get("url"), "http_status": meta.get("status"), "retrieved_at_utc": meta.get("retrieved_at_utc"),
                    "timestamp_ok": ts_ok, "accession_in_url": acc_ok, "cik_in_url": cik_ok,
                    "validation_ok": val_ok, "validation_error": val_err, "validation": val, "content": content,
                    "meta_has_validation_record": "validation" in meta,
                    "generation": ("PRE_RESUME" if k in prev else "RESUMED_RUN") if prev else "UNKNOWN",
                    "pre_resume_identical": (prev[k] == _sha(body)) if k in prev else None})
        row["ok"] = all([row["sha256"] == row["meta_sha256"], row["bytes"] == row["meta_bytes"], row["meta_url"] == u,
                         row["http_status"] == 200, ts_ok, acc_ok, cik_ok, val_ok, content["ok"],
                         row["pre_resume_identical"] is not False])
        row["status"] = "VERIFIED" if row["ok"] else "UNRESOLVED"
        rows.append(row)
    base: Dict[str, Any] = {}
    if baseline_dir is not None and pre_resume_snapshot is not None and snapshot_root is not None:
        rel_b = baseline_dir.resolve().relative_to(snapshot_root.resolve()).as_posix()
        ok = bad = 0
        for line in pre_resume_snapshot.read_text(encoding="utf-8").splitlines():
            sha, rel = line.split(" ", 1)
            rel = rel.strip().lstrip("*").lstrip("./")
            if rel.startswith(rel_b + "/"):
                p = snapshot_root / rel
                if p.is_file() and _sha(p.read_bytes()) == sha:
                    ok += 1
                else:
                    bad += 1
        base = {"files_in_snapshot": ok + bad, "identical": ok, "changed_or_missing": bad,
                "meta_records": len(list((baseline_dir / "raw").glob("*.meta.json")))}
    gens = Counter(r.get("generation") for r in rows)
    return {
        "audit_version": AUDIT_VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
        "archive_dir": archive_dir.as_posix(), "manifest": manifest_path.as_posix(),
        "manifest_sha256": _sha(manifest_path.read_bytes()),
        "counts": {"manifest_items": len(items), "unique_manifest_urls": len(set(urls)), "bin_files": len(bins),
                   "meta_files": len(metas), "paired": len(bins & metas), "orphan_bins": sorted(bins - metas),
                   "orphan_metas": sorted(metas - bins), "other_files": others,
                   "archive_keys_not_in_manifest": sorted((bins | metas) - set(expected_keys)),
                   "manifest_urls_missing": [r["url"] for r in rows if r["status"] == "MISSING"],
                   "duplicate_manifest_urls": sorted(u for u, c in Counter(urls).items() if c > 1),
                   "verified": sum(1 for r in rows if r["status"] == "VERIFIED"),
                   "unresolved": sum(1 for r in rows if r["status"] != "VERIFIED"),
                   "pre_resume": gens.get("PRE_RESUME", 0), "resumed_run": gens.get("RESUMED_RUN", 0),
                   "pre_resume_identical": sum(1 for r in rows if r.get("pre_resume_identical") is True)},
        "baseline_883": base, "items": rows,
        "unresolved_items": [{k: r.get(k) for k in ("index", "symbol", "category", "document", "status", "validation_error", "content")}
                             for r in rows if r["status"] != "VERIFIED"],
    }


def render(a: Mapping[str, Any], sbux_excerpt: str) -> str:
    c = a["counts"]
    L = ["# Supplemental SEC archive: independent audit", "",
         f"`{a['audit_version']}` generated {a['generated_at_utc']}. Read-only: no network request, no re-fetch, no archive "
         "change, no identity adjudication. **Phase 1 remains BLOCKED.**", "",
         f"Archive `{a['archive_dir']}`; manifest `{a['manifest']}` (sha256 {a['manifest_sha256']}).", "",
         "## Counts", "", "| Item | Value |", "|---|---|"]
    L += [f"| {k} | {v if not isinstance(v, list) else (len(v) if v else 0)} |" for k, v in c.items()]
    b = a.get("baseline_883") or {}
    L += ["", f"Original 883-response baseline vs the snapshot taken before the resumed run: {b.get('identical')}/"
          f"{b.get('files_in_snapshot')} files identical ({b.get('meta_records')} meta records).", "",
          "## Per-document results", "",
          "| # | Symbol | Category | Document | Run | HTTP | Bytes | SHA ok | Accession/CIK in URL | Validation | Actual form | Content check | Status |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in a["items"]:
        if r["status"] == "MISSING":
            L.append(f"| {r['index']} | {r['symbol']} | {r['category']} | {r['document']} | - | - | - | - | - | - | - | - | **MISSING** |")
            continue
        ct = r["content"]
        form = ct.get("form") or ct.get("edgar_type") or ct.get("root")
        extra = (" syms=" + ",".join(ct["cover_trading_symbols"][:4])) if ct.get("cover_trading_symbols") else ""
        L.append(f"| {r['index']} | {r['symbol']} | {r['category']} | `{r['document']}` | {r['generation']} | {r['http_status']} | "
                 f"{r['bytes']} | {r['sha256'] == r['meta_sha256']} | {r['accession_in_url']}/{r['cik_in_url']} | "
                 f"{'PASS' if r['validation_ok'] else 'FAIL'} | {form} | {ct['kind']}: {ct['ok']}{extra} | **{r['status']}** |")
    L += ["", "## Unresolved documents", ""]
    L += [f"- #{u['index']} {u['symbol']} {u['category']} `{u['document']}`: {u['validation_error'] or u['content']}"
          for u in a["unresolved_items"]] or ["- none"]
    L += ["", "## Delisting-family documents (what was removed)", "",
          "| # | Symbol | Document | Form | Filed by | Class of security | Common stock affected |", "|---|---|---|---|---|---|---|"]
    for r in a["items"]:
        ct = r.get("content") or {}
        if ct.get("kind") == "DELISTING_FAMILY":
            f25 = ct.get("form25") or {}
            L.append(f"| {r['index']} | {r['symbol']} | `{r['document']}` | {ct.get('form')} | {f25.get('exchange_name', '-')} | "
                     f"{f25.get('class_of_security', 'not parsed (HTML body)')} | "
                     f"{f25.get('affects_common_stock', 'to be read at adjudication')} |")
    L += ["", "## SBUX `v70697ae8-a12ga.txt` (accession 0001095811-01-500653), previously rejected", "",
          "```", sbux_excerpt, "```", ""]
    return "\n".join(L)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only audit of a supplemental SEC archive")
    ap.add_argument("--archive-dir", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--baseline-dir", required=True)
    ap.add_argument("--pre-resume-snapshot", required=True)
    ap.add_argument("--snapshot-root", required=True)
    a = ap.parse_args(argv)
    from .b2_2_reclassify import no_network

    arch = Path(a.archive_dir)
    out = arch / "reports"
    names = ("SUPPLEMENTAL_SEC_ARCHIVE_AUDIT.md", "supplemental_sec_archive_audit.json")
    for n in names:
        if (out / n).exists():
            raise FileExistsError(out / n)
    with no_network() as att:
        res = audit(archive_dir=arch, manifest_path=Path(a.manifest), pre_resume_snapshot=Path(a.pre_resume_snapshot),
                    snapshot_root=Path(a.snapshot_root), baseline_dir=Path(a.baseline_dir))
    res["network_connect_attempts"] = att["connect_attempts"]
    sbux = next(r for r in res["items"] if r["document"] == "v70697ae8-a12ga.txt")
    body = (arch / "raw" / f"{sbux['key']}.bin").read_bytes().decode("latin-1")
    lines = [ln.rstrip() for ln in body.splitlines() if ln.strip()]
    excerpt = "\n".join(lines[:40])
    res["sbux_txt"] = {"edgar_type": sbux["content"].get("edgar_type"), "bytes": sbux.get("bytes"),
                       "mentions_starbucks": "starbucks" in body.lower(),
                       "states_sec": "securities and exchange commission" in body.lower(),
                       "mentions_form_8a": bool(re.search(r"form\s+8-a", body, re.I)),
                       "first_lines": lines[:40]}
    out.mkdir(exist_ok=True)
    (out / names[1]).write_text(json.dumps(res, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    (out / names[0]).write_text(render(res, excerpt), encoding="utf-8")
    print(json.dumps({"counts": res["counts"], "baseline_883": res["baseline_883"], "sbux": {k: v for k, v in res["sbux_txt"].items() if k != "first_lines"},
                      "network_connect_attempts": res["network_connect_attempts"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
