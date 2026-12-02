"""Offline integrity verification of a SEC evidence archive built from a URL manifest plus explicit CIK histories.

Checks every body/meta pair (hash, length, URL key, status), that the archive holds exactly the expected URLs
(manifest URLs + everything ``collect_cik_history`` derives for each CIK: submissions, its overflow files, the selected
filings' FilingSummary.xml and DEI cover report), overflow linkage (filing counts) and accession consistency.
Read-only; no network; exit 0 = pass, 1 = fail (so it can gate a manual retrieval sequence).
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import security_identity_evidence as SI


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def verify(*, archive_dir: Path, manifest_path: Optional[Path], ciks: Sequence[int],
           cover_symbols: Optional[Dict[int, str]] = None) -> Dict[str, Any]:
    from .supplemental_sec_audit import _cover_symbols

    raw = archive_dir / "raw"
    problems: List[str] = []
    bins = {p.name[:-4] for p in raw.glob("*.bin")}
    metas = {p.name[:-len(".meta.json")] for p in raw.glob("*.meta.json")}
    others = sorted(p.name for p in raw.iterdir() if not p.name.endswith((".bin", ".meta.json")))
    if bins - metas or metas - bins or others:
        problems.append(f"orphans/others: bins_without_meta={sorted(bins - metas)} metas_without_bin={sorted(metas - bins)} other={others}")
    by_url: Dict[str, Dict[str, Any]] = {}
    for k in sorted(bins & metas):
        meta = json.loads((raw / f"{k}.meta.json").read_text(encoding="utf-8"))
        body = (raw / f"{k}.bin").read_bytes()
        u = str(meta.get("url"))
        if _sha(u.encode("utf-8"))[:32] != k:
            problems.append(f"{k}: key does not match its URL")
        if _sha(body) != meta.get("sha256") or len(body) != meta.get("bytes"):
            problems.append(f"{u}: hash or length mismatch")
        if u in by_url:
            problems.append(f"{u}: duplicate archive entry")
        by_url[u] = {"status": meta.get("status"), "bytes": len(body), "body": body}
    _arc = SI.EvidenceArchive(archive_dir, None, offline=True)

    class _Safe:
        """Archive reads that report a failed hash check as a problem instead of aborting the verification."""

        @staticmethod
        def cached(url: str) -> Optional[bytes]:
            try:
                return _arc.cached(url)
            except RuntimeError as e:
                problems.append(str(e))
                return None

    arc = _Safe()
    expected: Dict[str, str] = {}
    if manifest_path is not None:
        for it in json.loads(manifest_path.read_text(encoding="utf-8"))["items"]:
            expected[it["url"]] = "manifest"
    cik_reports = {}
    for cik in ciks:
        rep: Dict[str, Any] = {"cik": cik}
        sub_url = SI.SEC_SUBMISSIONS_URL.format(cik=int(cik))
        expected[sub_url] = f"cik{cik}:submissions"
        sub_b = arc.cached(sub_url)
        if sub_b is None:
            problems.append(f"CIK {cik}: submissions not archived")
            cik_reports[cik] = rep
            continue
        sub = json.loads(sub_b)
        extra = []
        files = sub.get("filings", {}).get("files") or []
        for fobj in files:
            u = SI.SEC_SUBMISSIONS_FILE_URL.format(name=fobj["name"])
            expected[u] = f"cik{cik}:overflow"
            b = arc.cached(u)
            if b is None:
                problems.append(f"CIK {cik}: overflow {fobj['name']} not archived")
                continue
            ov = json.loads(b)
            extra.append(ov)
            n = len(ov.get("accessionNumber") or [])
            if fobj.get("filingCount") is not None and int(fobj["filingCount"]) != n:
                problems.append(f"CIK {cik}: overflow {fobj['name']} holds {n} filings, index says {fobj['filingCount']}")
        filings = SI.submissions_filings(sub, extra)
        accs = {f["accessionNumber"] for f in filings}
        sel = SI.select_filings(filings)
        chosen = [x for x in [sel["pre"], sel["post"]] + sel["annual"] if x]
        seen_acc = set()
        covers = []
        for f in chosen:
            if f["accessionNumber"] in seen_acc:
                continue
            seen_acc.add(f["accessionNumber"])
            fs_url = SI.SEC_ARCHIVE_URL.format(cik=int(cik), acc=SI._acc(f), file="FilingSummary.xml")
            expected[fs_url] = f"cik{cik}:filing_summary"
            fs = arc.cached(fs_url)
            if fs is None:
                problems.append(f"CIK {cik}: FilingSummary for {f['accessionNumber']} not archived")
                continue
            rf = SI.cover_report_file(fs)
            if not rf:
                problems.append(f"CIK {cik}: no cover report in FilingSummary {f['accessionNumber']}")
                continue
            cov_url = SI.SEC_ARCHIVE_URL.format(cik=int(cik), acc=SI._acc(f), file=rf)
            expected[cov_url] = f"cik{cik}:cover"
            cov = arc.cached(cov_url)
            if cov is None:
                problems.append(f"CIK {cik}: cover {rf} for {f['accessionNumber']} not archived")
                continue
            syms = _cover_symbols(cov)
            want = (cover_symbols or {}).get(int(cik))
            if want and want not in syms:
                problems.append(f"CIK {cik}: cover {f['accessionNumber']} does not list {want} ({syms[:5]})")
            covers.append({"accession": f["accessionNumber"], "form": f["form"], "filing_date": f["filingDate"],
                           "cover_file": rf, "symbols": syms[:6]})
        bad_acc = [c["accession"] for c in covers if c["accession"] not in accs]
        if bad_acc:
            problems.append(f"CIK {cik}: accessions not in submissions: {bad_acc}")
        rep.update({"name": sub.get("name"), "tickers": sub.get("tickers"), "overflow_files": [f["name"] for f in files],
                    "filings_in_index": len(filings), "selected_filings": len(seen_acc), "covers": covers,
                    "expected_urls": sum(1 for v in expected.values() if v.startswith(f"cik{cik}:"))})
        cik_reports[cik] = rep
    missing = sorted(u for u in expected if u not in by_url)
    unexpected = sorted(u for u in by_url if u not in expected)
    non200 = sorted(u for u, v in by_url.items() if v["status"] != 200)
    problems += [f"missing: {u}" for u in missing] + [f"unexpected: {u}" for u in unexpected] + [f"non-200: {u}" for u in non200]
    return {"archive_dir": archive_dir.as_posix(), "pairs": len(bins & metas), "expected_urls": len(expected),
            "manifest_urls": sum(1 for v in expected.values() if v == "manifest"), "cik_reports": cik_reports,
            "missing": missing, "unexpected": unexpected, "non_200": non200, "problems": problems,
            "status": "PASS" if not problems else "FAIL"}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Offline integrity verification of a SEC evidence archive")
    ap.add_argument("--archive-dir", required=True)
    ap.add_argument("--urls-file", default=None)
    ap.add_argument("--ciks", nargs="*", type=int, default=[])
    ap.add_argument("--cover-symbol", nargs="*", default=[], help="CIK=SYMBOL expected on that CIK's cover pages")
    ap.add_argument("--report", default=None, help="optional NEW json file for the result")
    a = ap.parse_args(argv)
    from .b2_2_reclassify import no_network

    cs = {int(x.split("=")[0]): x.split("=")[1].upper() for x in a.cover_symbol}
    with no_network() as att:
        res = verify(archive_dir=Path(a.archive_dir), manifest_path=Path(a.urls_file) if a.urls_file else None,
                     ciks=a.ciks, cover_symbols=cs)
    res["network_connect_attempts"] = att["connect_attempts"]
    if a.report:
        rp = Path(a.report)
        if rp.exists():
            raise FileExistsError(rp)
        rp.write_text(json.dumps(res, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in res.items() if k not in ("cik_reports",)}, indent=2)[:4000])
    for cik, r in res["cik_reports"].items():
        print(f"CIK {cik}: {r.get('name')} overflow={r.get('overflow_files')} selected_filings={r.get('selected_filings')} "
              f"covers={[c['filing_date'] + ' ' + c['form'] for c in r.get('covers', [])]}")
    print(f"ARCHIVE VERIFICATION: {res['status']}")
    return 0 if res["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
