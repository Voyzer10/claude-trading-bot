"""Phase 1 Task 1: identity closure for the 95-instrument universe and security master v4 (offline, no network).

Builds on ``identity_adjudication`` (v2 rules, which verified the 40 pilot securities) and adds evidence-based
resolutions for the 53 non-pilot equities. Each resolution is applied only when the archived documents establish it,
and is recorded with document URLs and SHA-256 hashes:

* EXCHANGE_TRANSFER: an issuer Form 25 removing the common class from the old exchange and a Form 8-A12B registering it
  on the new exchange, filed within 5 days of each other inside the window. Every cover page is evaluated against the
  exchange in effect on its filing date. The switch is New York midnight after the later filing (the approved WMT rule).
* MIC_CORRECTION: every available cover page and the current directory agree on one exchange that differs from the seed
  master, and there is no transfer filing. The seed MIC is corrected and the permanent instrument id is kept.
* LISTED_AFTER_BOUNDARY: the issuer's first 12(b) registration is after 2019-12-31 and it filed no periodic report
  before it. BOUNDARY_PRE does not apply; the archived 8-A12B body must register a common class on the expected
  exchange. The listing start is bounded below by the registration date; the first trading session comes from the
  SIP data (``first_trading_session``: PENDING_DATA until retrieved), and no bar before it is ever expected.
* REGISTRATION_BRIDGE (BOUNDARY_PRE only): the pre-boundary cover is missing or names no exchange, a 12(b)
  registration of the class predates the boundary, the first post-boundary cover confirms ticker and exchange, and no
  delisting filing between them removes the common class.
* UNAVAILABLE_COVER_BRIDGE: a cover page that is absent from the archive (never one that contradicts) is bridged when
  the nearest earlier and later evidence agree on ticker, class and exchange, with no common-class delisting or
  unpaired registration in between.
* SUCCESSION: an 8-K12B under Rule 12g-3 with a one-for-one exchange of the class under the same symbol. A successor
  with a new CIK needs the predecessor's archived evidence, otherwise the record stays PENDING_EVIDENCE.
* TICKER_CHANGE: covers before the change carry the former ticker for the same class and exchange. VERIFIED only when
  an archived document states the effective date ("began trading ... "SYM" ... on <date>", or v4.1: "changed ... its
  ticker symbol to "SYM"" with the nearest preceding "On <date>" of the same report); otherwise PENDING_EVIDENCE with the
  bounding covers recorded. The symbol mapping switches at New York midnight of the stated date.
* PREDECESSOR_ISSUER (v4.1): a Rule 12g-3 successor with a new CIK is verified from the predecessor's archived evidence:
  the predecessor's name (from its archived submissions) appears in the 8-K12B; its pre- and post-boundary and annual
  covers list the same ticker and class on the exchange in effect; its only common-class removals are filed within
  [-10, +5] days of the succession. The listing history gets a predecessor and a successor issuer period (same
  instrument, same exchange) split at New York midnight of the succession date.

ETF benchmarks (SPY, QQQ) are adjudicated separately from N-CEN exchange/ticker statements and kept out of the
common-stock master (separate registry in the same versioned directory). v4.1: a change of registrant type (UIT ->
open-end) is resolved only by the trust's own archived documents: a post-change prospectus stating the effective date
of the reclassification and the same listing exchange and ticker, and the proxy stating that the change amends the
trust's governing instruments (same trust, same shares: no exchange of shares).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from . import identity_adjudication as IA
from . import security_identity_evidence as SI

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
ADJ_VERSION = "identity-closure-v4.1"
MASTER_VERSION = "security_master_v4_1"
PREDECESSOR_REMOVAL_WINDOW = (-10, 5)        # days around the succession date
EXCHANGE_TEXT = (("nasdaq", "XNAS"), ("new york stock exchange", "XNYS"), ("nyse arca", "ARCX"), ("nyse", "XNYS"))
TRANSFER_PAIR_MAX_DAYS = 5
BRIDGEABLE = ("cover page not available",)
PRE_BRIDGEABLE = ("cover page not available", "missing exchange field on cover")


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _d(s: str) -> date:
    return date.fromisoformat(str(s)[:10])


def exchange_mic(text: str) -> Optional[str]:
    low = text.lower()
    for name, mic in EXCHANGE_TEXT:
        if name in low:
            return mic
    return None


def parse_registration(body: bytes) -> Dict[str, Any]:
    """Class and exchange from a Form 8-A12B body ("Title of each class ... Name of each exchange ...")."""
    t = IA._text(body)
    m = re.search(r"Name of (?:each )?exchange on which (?:each class is )?to be (?:so )?registered(.{0,400})", t, re.I)
    seg = m.group(1) if m else ""
    seg = re.split(r"If this form relates", seg)[0]
    cls_ok = any(k in seg.lower() for k in SI.CLASS_OK)
    return {"segment": seg.strip()[:300], "common_class": cls_ok, "mic": exchange_mic(seg)}


def parse_form25(body: bytes) -> Dict[str, Any]:
    """Old exchange and class scope of an issuer Form 25 (HTML) body."""
    t = IA._text(body)
    sc = IA.delisting_scope(body)
    m = re.search(r"(.{0,200})\(Exact name of (?:Issuer|registrant) as specified in its charter, and name of Exchange", t, re.I)
    return {"mic": exchange_mic(m.group(1)) if m else None, "affects_common": sc["affects_common"],
            "classes_text": sc["classes_text"], "format": sc["format"]}


class Evidence:
    """Archive access + supplemental items for one issuer (all reads hash-verified by the archives)."""

    def __init__(self, multi: IA.MultiArchive, items: Sequence[Mapping[str, Any]]) -> None:
        self.multi = multi
        self.items = list(items)

    def body(self, url: str) -> Optional[bytes]:
        return self.multi.cached(url)

    def ref(self, it: Mapping[str, Any]) -> Dict[str, Any]:
        b = self.body(str(it["url"]))
        return {"url": it["url"], "form": it.get("form"), "filing_date": it.get("filingDate"),
                "accession": it.get("accessionNumber"), "sha256": _sha(b) if b else None, "archived": b is not None}

    def of(self, sym: str, cat: str) -> List[Mapping[str, Any]]:
        return [it for it in self.items if it.get("symbol") == sym and cat in str(it.get("category"))]


def find_transfer(ev: Evidence, sym: str) -> Optional[Dict[str, Any]]:
    """Issuer Form 25 (common, old exchange) + Form 8-A12B (common, new exchange) filed within 5 days, in window."""
    f25s = [it for it in ev.of(sym, "FORM25") if it.get("form") == "25"]
    f8as = [it for it in ev.of(sym, "FORM8A12B")]
    best = None
    for a in f25s:
        da = _d(a["filingDate"])
        if not (SI.BOUNDARY < da <= SI.WINDOW_END):
            continue
        ba = ev.body(a["url"])
        if ba is None:
            continue
        p25 = parse_form25(ba)
        if not (p25["affects_common"] and p25["mic"]):
            continue
        for b in f8as:
            db = _d(b["filingDate"])
            if abs((db - da).days) > TRANSFER_PAIR_MAX_DAYS:
                continue
            bb = ev.body(b["url"])
            if bb is None:
                continue
            reg = parse_registration(bb)
            if reg["common_class"] and reg["mic"] and reg["mic"] != p25["mic"]:
                filed = max(da, db)
                from zoneinfo import ZoneInfo

                sw = datetime.combine(filed + timedelta(days=1), datetime.min.time(),
                                      tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
                best = {"old_mic": p25["mic"], "new_mic": reg["mic"], "effective_switch_utc": sw.isoformat(),
                        "effective_switch_basis": f"New York midnight after the later filing ({filed.isoformat()})",
                        "form25": {**ev.ref(a), "classes_text": p25["classes_text"]},
                        "form8a12b": {**ev.ref(b), "segment": reg["segment"]}}
    return best


class Timeline:
    def __init__(self, initial_mic: str, transfer: Optional[Mapping[str, Any]]) -> None:
        self.initial, self.tr = initial_mic, transfer

    def at(self, d: date) -> str:
        from zoneinfo import ZoneInfo

        # a dated document belongs to the New York calendar day; the switch is New York midnight
        if self.tr and datetime.combine(d, datetime.min.time(), tzinfo=ZoneInfo("America/New_York")) >=                 datetime.fromisoformat(self.tr["effective_switch_utc"]):
            return str(self.tr["new_mic"])
        return str(self.tr["old_mic"]) if self.tr else self.initial

    @property
    def current(self) -> str:
        return str(self.tr["new_mic"]) if self.tr else self.initial


def _equity_symbols(cov: Optional[Mapping[str, Any]]) -> List[str]:
    if not cov or not cov.get("securities"):
        return []
    return [str(r["symbol"]).strip().upper() for r in cov["securities"]
            if r.get("symbol") and r.get("title") and any(k in str(r["title"]).lower() for k in SI.CLASS_OK)]


def _cover_state(cov: Optional[Mapping[str, Any]], tickers: Sequence[str], mic: str) -> Tuple[bool, str, Optional[str]]:
    """(ok, reason, ticker matched) for any of the accepted tickers."""
    last = (False, "cover page not available", None)
    for t in tickers:
        ok, why = SI._states(cov, t, mic)
        if ok:
            return True, "ok", t
        last = (False, why, None)
    return last


def ny_midnight(d: date) -> datetime:
    """UTC instant of New York midnight at the start of ``d``."""
    return datetime.combine(d, time(0), NY).astimezone(UTC)


def stated_ticker_change_date(text: str, sym: str) -> Optional[str]:
    """Effective date of a change to ticker ``sym`` as stated by the document itself, or None."""
    m = re.search(rf"(?:began|begin|commenced|commence) trading[^.]{{0,120}}[\"“]{re.escape(sym)}[\"”][^.]{{0,80}}?"
                  r"(?:on|effective) ([A-Z][a-z]+ \d{1,2}, \d{4})", text)
    if m:
        return datetime.strptime(m.group(1), "%B %d, %Y").date().isoformat()
    m2 = re.search(rf"chang\w*[^.]{{0,160}}ticker symbol to [\"“]{re.escape(sym)}[\"”]", text)
    if m2:
        dates = re.findall(r"\bOn ([A-Z][a-z]+ \d{1,2}, \d{4})", text[max(0, m2.start() - 1500):m2.start()])
        if dates:
            return datetime.strptime(dates[-1], "%B %d, %Y").date().isoformat()
    return None


def predecessor_evidence(*, multi: IA.MultiArchive, ev: Evidence, sym: str, succession: Mapping[str, Any],
                         candidates: Sequence[int], mic: str) -> Optional[Dict[str, Any]]:
    """Archived evidence of the issuer a Rule 12g-3 successor replaced (None when no candidate is archived/named)."""
    body = ev.body(str(succession["url"]))
    text = IA._text(body) if body else ""
    eff = _d(succession["effective_date"])
    for pcik in candidates:
        sb = multi.cached(SI.SEC_SUBMISSIONS_URL.format(cik=pcik))
        if sb is None:
            continue
        sub = json.loads(sb)
        name = str(sub.get("name") or "")
        if not name or name not in text:
            continue
        extra = [json.loads(b) for fobj in (sub.get("filings", {}).get("files") or [])
                 if (b := multi.cached(SI.SEC_SUBMISSIONS_FILE_URL.format(name=fobj["name"]))) is not None]
        filings = SI.submissions_filings(sub, extra)
        sel = SI.select_filings(filings)
        pre = SI._cover_for(multi, pcik, sel["pre"])                        # type: ignore[arg-type]
        post = SI._cover_for(multi, pcik, sel["post"])                      # type: ignore[arg-type]
        annual = [SI._cover_for(multi, pcik, f) for f in sel["annual"] if _d(f["filingDate"]) < eff]  # type: ignore[arg-type]
        problems = []
        for label, cov in (("pre", pre), ("post", post), *((f"annual {i}", c) for i, c in enumerate(annual))):
            ok, why, _ = _cover_state(cov, [sym], mic)
            if not ok:
                problems.append(f"{label}: {why}")
        lo, hi = PREDECESSOR_REMOVAL_WINDOW
        removals, other = [], []
        for f in filings:
            if f["form"] in ("25", "25-NSE") and SI.BOUNDARY < _d(f["filingDate"]):
                inside = lo <= (_d(f["filingDate"]) - eff).days <= hi
                (removals if inside else other).append({k: f.get(k) for k in ("form", "filingDate", "accessionNumber")})
        if other:
            problems.append(f"common-class removal outside the succession window: {other}")
        if not pre or _d(pre["filing"]["filingDate"]) > SI.BOUNDARY:
            problems.append("no pre-boundary predecessor cover")
        return {"ok": not problems, "cik": int(pcik), "name": name, "former_names": sub.get("formerNames"),
                "named_in_8k12b": True, "covers": {"pre": pre, "post": post, "annual": annual},
                "succession_removals": removals, "problems": problems,
                "submissions_sha256": _sha(sb)}
    return None


def _public_predecessor(p: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    if not p:
        return None

    def ref(c: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
        return None if not c else {"filing": c.get("filing"), "cover_sha256": c.get("cover_sha256"),
                                   "securities": c.get("securities")}

    return {**{k: v for k, v in p.items() if k != "covers"},
            "covers": {"pre": ref(p["covers"]["pre"]), "post": ref(p["covers"]["post"]),
                       "annual": [ref(c) for c in p["covers"]["annual"]]}}


def adjudicate_equity(*, base: Dict[str, Any], ev: Evidence, directory: Mapping[str, Mapping[str, str]],
                      multi: IA.MultiArchive, predecessor_ciks: Sequence[int] = ()) -> Dict[str, Any]:
    """Apply the v4 resolutions to a v2 base adjudication (``identity_adjudication`` rules already applied)."""
    sym = base["symbol"]
    if base.get("status") == "VERIFIED" or "cik" not in base:
        mic = str(base.get("master_mic"))
        return {**base, "v4_resolutions": [], "pending": [], "listing": {"basis": "ACTIVE_AT_BOUNDARY"},
                "exchange_timeline": {"initial_mic": mic, "current_mic": mic, "transfer": None, "mic_correction": None},
                "ticker_change": None, "succession": None}
    checks = base["checks"]
    cik = int(base["cik"])
    res: List[str] = []
    pending: List[str] = []
    seed_mic = str(base.get("master_mic"))
    sub = json.loads(multi.cached(SI.SEC_SUBMISSIONS_URL.format(cik=cik)) or b"{}")
    extra = [json.loads(b) for fobj in (sub.get("filings", {}).get("files") or [])
             if (b := multi.cached(SI.SEC_SUBMISSIONS_FILE_URL.format(name=fobj["name"]))) is not None]
    filings = SI.submissions_filings(sub, extra)
    sel = SI.select_filings(filings)
    pre = checks["BOUNDARY_PRE"].get("evidence")
    post = checks["BOUNDARY_POST"].get("evidence")
    annual = [SI._cover_for(multi, cik, f) for f in sel["annual"]]       # type: ignore[arg-type]
    dirent = directory.get(sym) or {}

    # ---- succession (8-K12B, Rule 12g-3, one-for-one, same symbol)
    succession = None
    for it in ev.of(sym, "SUCCESSOR_8K12B"):
        b = ev.body(it["url"])
        if b is None:
            continue
        t = IA._text(b)
        succ_cik = int(str(it.get("cik") or cik))
        facts = {"rule_12g3_successor": bool(re.search(r"successor (issuer|registrant)", t, re.I)) and "12g-3" in t,
                 "one_for_one": bool(re.search(r"(converted|exchanged)[^.]{0,160}\b(into|for) one\b", t, re.I)),
                 "same_symbol": bool(re.search(rf"(symbol|ticker)[^.]{{0,40}}[\"“]{re.escape(sym)}[,\"”]", t)) or
                 bool(re.search(r"same (ticker )?symbol", t, re.I)) or
                 bool(re.search(rf"\b{re.escape(sym)}\s+(The )?(New York Stock Exchange|NYSE|Nasdaq)", t))}
        m = re.search(r"commence trading on [^.]{0,60}? on ([A-Z][a-z]+ \d{1,2}, \d{4})", t) or \
            re.search(r"(?:Effective Time|Closing Date)[^.]{0,80}?([A-Z][a-z]+ \d{1,2}, \d{4})", t)
        eff = datetime.strptime(m.group(1), "%B %d, %Y").date().isoformat() if m else it.get("filingDate")
        succession = {**ev.ref(it), "facts": facts, "effective_date": eff, "successor_cik": succ_cik,
                      "same_cik_as_current_registrant": succ_cik == cik,
                      "ok": all(facts.values())}
    pre_reg = [f for f in filings if f["form"] in SI.REGISTRATION_FORMS and _d(f["filingDate"]) <= SI.BOUNDARY]
    periodic_before = [f for f in filings if f["form"] in SI.PERIODIC_FORMS and _d(f["filingDate"]) <= SI.BOUNDARY]
    needs_predecessor = bool(succession) and not periodic_before   # a new successor CIK: boundary evidence is the predecessor's
    predecessor = None
    if needs_predecessor:
        assert succession is not None
        predecessor = predecessor_evidence(multi=multi, ev=ev, sym=sym, succession=succession,
                                           candidates=predecessor_ciks, mic=seed_mic)
        if predecessor and predecessor["ok"]:
            pre, post = predecessor["covers"]["pre"], predecessor["covers"]["post"]
            annual = [*predecessor["covers"]["annual"], *annual]
            res.append(f"PREDECESSOR_ISSUER CIK{predecessor['cik']:010d} ({predecessor['name']}) covers the boundary and "
                       f"continuity until the succession {succession['effective_date']}")
        else:
            pending.append("SUCCESSION: successor CIK has no pre-boundary filings; the predecessor issuer's archived "
                           "submissions and pre-boundary cover are required"
                           + (f" (candidate evidence rejected: {predecessor['problems']})" if predecessor else
                              " (not in any local archive)"))

    # ---- exchange timeline (transfer or seed-MIC correction)
    transfer = find_transfer(ev, sym)
    tl = Timeline(seed_mic, transfer)
    if transfer:
        res.append(f"EXCHANGE_TRANSFER {transfer['old_mic']}->{transfer['new_mic']} at {transfer['effective_switch_utc']}")
    covers = [c for c in [pre, post, *annual] if c and c.get("securities")]
    named = set()
    for c in covers:
        for r in c["securities"]:
            if (r.get("symbol") or "").strip().upper() == sym and r.get("exchange"):
                m2 = exchange_mic(str(r["exchange"]))
                if m2:
                    named.add(m2)
    mic_correction = None
    if not transfer and len(named) == 1 and next(iter(named)) != seed_mic and dirent.get("mic") == next(iter(named)):
        mic_correction = {"seed_mic": seed_mic, "evidenced_mic": next(iter(named)), "covers_checked": len(covers),
                          "directory_mic": dirent.get("mic")}
        tl = Timeline(next(iter(named)), None)
        res.append(f"MIC_CORRECTION {seed_mic}->{mic_correction['evidenced_mic']} (every cover + current directory)")

    # ---- accepted tickers (former ticker of the same class when a ticker change is evidenced)
    tickers = [sym]
    ticker_change = None
    olds = sorted({s for c in covers for s in _equity_symbols(c) if s != sym and " " not in s})
    news = [c for c in covers if sym in _equity_symbols(c)]
    if olds and news and ev.of(sym, "TICKER_CHANGE"):
        old = olds[0]
        with_old = sorted(c["filing"]["filingDate"] for c in covers if old in _equity_symbols(c))
        with_new = sorted(c["filing"]["filingDate"] for c in covers if sym in _equity_symbols(c))
        stated = None
        for it in ev.of(sym, "TICKER_CHANGE"):
            b = ev.body(it["url"])
            t = IA._text(b) if b else ""
            eff_s = stated_ticker_change_date(t, sym)
            if eff_s:
                stated = {**ev.ref(it), "effective_date": eff_s}
        ticker_change = {"old_ticker": old, "new_ticker": sym, "last_cover_with_old": with_old[-1] if with_old else None,
                         "first_cover_with_new": with_new[0] if with_new else None, "stated_effective": stated}
        tickers = [sym, old]
        if stated:
            res.append(f"TICKER_CHANGE {old}->{sym} effective {stated['effective_date']}")
        else:
            pending.append(f"TICKER_CHANGE {old}->{sym}: effective date not stated in any archived document "
                           f"(bounded by covers {ticker_change['last_cover_with_old']} .. {ticker_change['first_cover_with_new']})")

    # ---- listed after the boundary
    regs_all = [f for f in filings if f["form"] in SI.REGISTRATION_FORMS]
    first_reg = min((f for f in regs_all), key=lambda f: f["filingDate"], default=None)
    listed_after = (first_reg is not None and _d(first_reg["filingDate"]) > SI.BOUNDARY and not periodic_before
                    and not succession)
    listing: Dict[str, Any] = {"basis": "ACTIVE_AT_BOUNDARY"}
    if listed_after:
        assert first_reg is not None
        body_items = [it for it in ev.of(sym, "FORM8A12B") if it.get("accessionNumber") == first_reg["accessionNumber"]]
        b = ev.body(body_items[0]["url"]) if body_items else None
        reg = parse_registration(b) if b else None
        reg_date = _d(first_reg["filingDate"])
        if reg and reg["common_class"] and reg["mic"] == tl.at(reg_date):
            checks["BOUNDARY_PRE"] = {"ok": True, "resolution": "NOT_APPLICABLE_LISTED_AFTER_BOUNDARY",
                                      "registration": {**ev.ref(body_items[0]), "segment": reg["segment"]}}
            listing = {"basis": "LISTED_AFTER_BOUNDARY", "registration_date": reg_date.isoformat(),
                       "listing_effective_lower_bound_utc": datetime.combine(reg_date, datetime.min.time(), tzinfo=UTC).isoformat(),
                       "first_trading_session": "PENDING_DATA (first SIP regular-session bar on/after the registration)",
                       "pre_listing_bars": "NONE_EXPECTED"}
            res.append(f"LISTED_AFTER_BOUNDARY (8-A12B {reg_date.isoformat()}, {reg['mic']})")
        else:
            pending.append("LISTED_AFTER_BOUNDARY: first 8-A12B body not archived or does not register a common class "
                           "on the expected exchange")

    # ---- re-evaluate cover checks against the timeline and accepted tickers
    def cover_check(cov: Optional[Mapping[str, Any]]) -> Tuple[bool, str]:
        if not cov:
            return False, "cover page not available"
        ok, why, _ = _cover_state(cov, tickers, tl.at(_d(cov["filing"]["filingDate"])))
        return ok, why

    if checks["BOUNDARY_PRE"].get("resolution") != "NOT_APPLICABLE_LISTED_AFTER_BOUNDARY":
        ok, why = cover_check(pre)
        checks["BOUNDARY_PRE"].update(ok=ok, detail=why)
    ok, why = cover_check(post)
    checks["BOUNDARY_POST"].update(ok=ok, detail=why)
    gaps = []
    for a in annual:
        ok, why = cover_check(a)
        if not ok:
            gaps.append((a["filing"]["filingDate"] if a else None, why))
    checks["CONTINUITY"].update(ok=bool(annual) and not gaps, transitions_or_gaps=gaps)

    delist_dates = []
    for f in sel["delistings"]:
        scopes = [s for s in (checks["NO_DELISTING"].get("class_scope_evidence") or []) if s["accession"] == f["accessionNumber"]]
        if transfer and f["accessionNumber"] == transfer["form25"]["accession"]:
            continue                                        # the paired transfer removal, not a delisting
        if scopes and all(s["affects_common"] is False for s in scopes):
            continue
        if succession and succession["ok"] and abs((_d(f["filingDate"]) - _d(succession["effective_date"])).days) <= 3:
            continue                                        # predecessor shares replaced 1:1 under the same symbol
        if f["form"] == "25-NSE" and not scopes:
            sc = [it for it in ev.items if it.get("accessionNumber") == f["accessionNumber"]]
            bb = ev.body(sc[0]["url"]) if sc else None
            if bb is not None and IA.delisting_scope(bb)["affects_common"] is False:
                continue
        delist_dates.append(_d(f["filingDate"]))

    def clean_between(a: date, b: date) -> bool:
        if any(a < x < b for x in delist_dates):
            return False
        regs_between = [f for f in regs_all if a < _d(f["filingDate"]) < b]
        if transfer:
            regs_between = [f for f in regs_between if f["accessionNumber"] != transfer["form8a12b"]["accession"]]
        return not regs_between or all(not _registers_common(ev, sym, f) for f in regs_between)

    # ---- REGISTRATION_BRIDGE for BOUNDARY_PRE
    bp = checks["BOUNDARY_PRE"]
    if not bp["ok"] and bp.get("detail") in PRE_BRIDGEABLE and checks["BOUNDARY_POST"]["ok"] and pre_reg and post:
        last_reg = max(pre_reg, key=lambda f: f["filingDate"])
        # anchor: a pre-boundary cover listing the ticker in its 12(b) table (exchange blank) proves 12(b) registration
        # at that date; otherwise the latest pre-boundary 12(b) registration filing
        anchor = (_d(pre["filing"]["filingDate"]) if pre and bp.get("detail") == "missing exchange field on cover"
                  else _d(last_reg["filingDate"]))
        if clean_between(anchor, _d(post["filing"]["filingDate"])):
            bp.update(ok=True, resolution="REGISTRATION_BRIDGE",
                      bridge={"anchor_date": anchor.isoformat(),
                              "anchor": "pre-boundary cover (12(b) table, exchange blank)" if anchor != _d(last_reg["filingDate"])
                              else {k: last_reg.get(k) for k in ("form", "filingDate", "accessionNumber")},
                              "confirming_cover": post["filing"], "reason_bridged": bp.get("detail")})
            res.append("BOUNDARY_PRE: registration bridge")

    # ---- UNAVAILABLE_COVER_BRIDGE for BOUNDARY_POST / CONTINUITY
    dated_ok: List[Tuple[date, str]] = []
    if checks["BOUNDARY_PRE"]["ok"]:
        anchor = (checks["BOUNDARY_PRE"].get("registration") or {}).get("filing_date") or (pre or {}).get("filing", {}).get("filingDate") \
            or (pre_reg and max(pre_reg, key=lambda f: f["filingDate"])["filingDate"])
        if anchor:
            dated_ok.append((_d(anchor), "boundary_pre"))
    for c in [post, *annual]:
        if c and cover_check(c)[0]:
            dated_ok.append((_d(c["filing"]["filingDate"]), c["filing"]["accessionNumber"]))
    dated_ok.sort()

    def bridge(fdate: date) -> Optional[Dict[str, Any]]:
        before = [x for x in dated_ok if x[0] < fdate]
        after = [x for x in dated_ok if x[0] > fdate]
        if before and after and clean_between(before[-1][0], after[0][0]):
            return {"earlier": [before[-1][0].isoformat(), before[-1][1]], "later": [after[0][0].isoformat(), after[0][1]]}
        return None

    bpost = checks["BOUNDARY_POST"]
    if not bpost["ok"] and bpost.get("detail") in BRIDGEABLE and post:
        br = bridge(_d(post["filing"]["filingDate"]))
        if br:
            bpost.update(ok=True, resolution="UNAVAILABLE_COVER_BRIDGE", bridge=br)
            res.append("BOUNDARY_POST: unavailable-cover bridge")
    cont = checks["CONTINUITY"]
    if not cont["ok"] and annual:
        still, bridged = [], []
        for fd, why in cont["transitions_or_gaps"]:
            br = bridge(_d(fd)) if (fd and why in BRIDGEABLE) else None
            (bridged if br else still).append({"filing_date": fd, "reason": why, "bridge": br})
        if not still:
            cont.update(ok=True, resolution="UNAVAILABLE_COVER_BRIDGE", bridged=bridged)
            res.append(f"CONTINUITY: {len(bridged)} unavailable cover(s) bridged")
        else:
            cont["unbridged"] = still

    # ---- current listing / security class / succession facts
    checks["CURRENT_LISTING"].update(ok=bool(dirent) and dirent.get("mic") == tl.current and dirent.get("test_issue") != "Y",
                                     expected_mic=tl.current)
    if succession:
        if not succession["ok"]:
            pending.append(f"SUCCESSION facts incomplete: {succession['facts']}")
        else:
            res.append(f"SUCCESSION Rule 12g-3 one-for-one effective {succession['effective_date']}")
    failed = [k for k, v in checks.items() if not v["ok"]]
    status = "VERIFIED" if not failed and not pending else ("PENDING_EVIDENCE" if not failed or pending else "UNVERIFIED")
    return {**base, "checks": checks, "status": status, "failed": failed, "pending": pending, "v4_resolutions": res,
            "exchange_timeline": {"initial_mic": tl.at(SI.BOUNDARY) if not listed_after else tl.at(_d(first_reg["filingDate"])),  # type: ignore[index]
                                  "current_mic": tl.current, "transfer": transfer, "mic_correction": mic_correction},
            "ticker_change": ticker_change, "succession": succession, "listing": listing,
            "predecessor": _public_predecessor(predecessor)}


def _registers_common(ev: Evidence, sym: str, f: Mapping[str, Any]) -> bool:
    """True if this 8-A12B registers a common class (unknown body counts as True: never bridge over it)."""
    items = [it for it in ev.items if it.get("accessionNumber") == f.get("accessionNumber")]
    b = ev.body(items[0]["url"]) if items else None
    return True if b is None else bool(parse_registration(b)["common_class"])


# ------------------------------------------------------------------------------------------------------ ETFs
ETF_TRUSTS = {"SPY": 884394, "QQQ": 1067839}


def etf_reclassification(ev: Evidence, sym: str, cik: int, mics: Sequence[str]) -> Dict[str, Any]:
    """UIT -> open-end reclassification of the same trust, from the trust's own archived prospectus and proxy."""
    out: Dict[str, Any] = {"ok": False, "problems": []}
    pros = [it for it in ev.of(sym, "ETF_POST_CONVERSION_PROSPECTUS") if f"/data/{cik}/" in str(it["url"])]
    prox = [it for it in ev.of(sym, "ETF_STRUCTURE_CHANGE_PROXY") if f"/data/{cik}/" in str(it["url"])]
    for it in pros:
        b = ev.body(str(it["url"]))
        if b is None:
            continue
        t = IA._text(b)
        m = re.search(r"Effective (?:after market close )?on ([A-Z][a-z]+ \d{1,2}, \d{4}), the Fund was reclassified as an "
                      r"open-end management investment company", t)
        prior = re.search(r"Prior to the Reclassification, the Fund operated as a unit investment trust", t)
        lst = re.search(rf"Principal U\.S\. Listing Exchange Ticker .{{0,160}}?(The Nasdaq Stock Market LLC|NYSE Arca, Inc\.)\s+"
                        rf"{re.escape(sym)}\b", t)
        if m and prior and lst:
            out.update(effective_date=datetime.strptime(m.group(1), "%B %d, %Y").date().isoformat(),
                       timing="after market close" if "after market close" in m.group(0) else "unspecified",
                       post_change_listing={"exchange": lst.group(1), "mic": exchange_mic(lst.group(1)), "ticker": sym},
                       prospectus=ev.ref(it))
    for it in prox:
        b = ev.body(str(it["url"]))
        if b is None:
            continue
        t = IA._text(b)
        if re.search(r"amendments to the Trust.s Governing Instruments", t) and re.search(r"will continue to operate as an ETF", t):
            out["proxy"] = {**ev.ref(it), "statements": ["amendments to the Trust's Governing Instruments",
                                                         "the Trust will continue to operate as an ETF"]}
    if "effective_date" not in out:
        out["problems"].append("no archived post-change prospectus of the trust states the reclassification date and listing")
    elif out["post_change_listing"]["mic"] not in mics:
        out["problems"].append(f"post-change listing {out['post_change_listing']} differs from the N-CEN listing {list(mics)}")
    if "proxy" not in out:
        out["problems"].append("no archived proxy of the trust states that the change amends its governing instruments")
    elif "effective_date" in out and _d(out["proxy"]["filing_date"]) > _d(out["effective_date"]):
        out["problems"].append("proxy filed after the stated effective date")
    out["ok"] = not out["problems"]
    return out


def adjudicate_etf(*, sym: str, cik: int, multi: IA.MultiArchive, directory: Mapping[str, Mapping[str, str]],
                   ev: Optional[Evidence] = None) -> Dict[str, Any]:
    sub_b = multi.cached(SI.SEC_SUBMISSIONS_URL.format(cik=cik))
    sub = json.loads(sub_b) if sub_b else {}
    extra = [json.loads(b) for fobj in (sub.get("filings", {}).get("files") or [])
             if (b := multi.cached(SI.SEC_SUBMISSIONS_FILE_URL.format(name=fobj["name"]))) is not None]
    filings = SI.submissions_filings(sub, extra)
    ncen = [f for f in filings if f["form"] == "N-CEN" and "2019-01-01" <= f["filingDate"] <= SI.WINDOW_END.isoformat()]
    rows = []
    for f in ncen:
        u = SI.SEC_ARCHIVE_URL.format(cik=cik, acc=SI._acc(f), file="primary_doc.xml")
        b = multi.cached(u)
        if b is None:
            rows.append({"filing_date": f["filingDate"], "url": u, "archived": False})
            continue
        t = b.decode("utf-8", "replace")
        listed = re.findall(r'<securityExchange\s+fundExchange="([A-Z]+)"\s+fundsTickerSymbol="([A-Z.]+)"', t)
        ictype = re.search(r"<investmentCompanyType>([^<]+)<", t)
        period = re.search(r"<reportEndingPeriod>([^<]+)<", t) or re.search(r"<fiscalYearEnd>([^<]+)<", t)
        rows.append({"filing_date": f["filingDate"], "url": u, "sha256": _sha(b), "archived": True, "listings": listed,
                     "investment_company_type": ictype.group(1) if ictype else None,
                     "report_period": period.group(1) if period else None})
    mf = multi.cached(SI.SEC_MF_TICKERS_URL)
    mfrow = None
    if mf:
        d = json.loads(mf)
        mfrow = next((dict(zip(d["fields"], r)) for r in d["data"] if r[d["fields"].index("symbol")] == sym), None)
    arch = [r for r in rows if r["archived"]]
    stated = [r for r in arch if (r.get("listings") or [])]
    mics = {m for r in stated for m, t in r["listings"] if t == sym}
    types = [r.get("investment_company_type") for r in arch if r.get("investment_company_type")]
    checks: Dict[str, Dict[str, Any]] = {}
    checks["TRUST_CIK"] = {"ok": bool(sub), "cik": cik, "name": sub.get("name"),
                           "submissions_tickers": sub.get("tickers"), "mf_lookup": mfrow}
    boundary_rows = [r for r in stated if _d(r["filing_date"]) <= date(2020, 12, 31)]
    checks["BOUNDARY"] = {"ok": any(any(t == sym for _, t in r["listings"]) for r in boundary_rows),
                          "ncen_filed_2019_2020": [{k: r[k] for k in ("filing_date", "listings", "sha256")} for r in boundary_rows],
                          "basis": "N-CEN filed 2019-2020 lists the fund's exchange and ticker for the fiscal years around 2019-12-31"}
    first_type = min(arch, key=lambda r: r["filing_date"]).get("investment_company_type") if arch else None
    nostmt = [r for r in arch if not any(t == sym for _, t in (r.get("listings") or []))]
    # a filing without the listing statement made after a change of registrant type belongs to the structure change
    # (handled as PENDING evidence below), not to an unexplained listing gap
    gaps = [r["filing_date"] for r in nostmt if r.get("investment_company_type") == first_type]
    after_change = [r["filing_date"] for r in nostmt if r.get("investment_company_type") != first_type]
    checks["CONTINUITY"] = {"ok": bool(arch) and len(mics) == 1 and not gaps,
                            "ncen_count": len(arch), "mics": sorted(mics), "filings_without_listing_statement": gaps,
                            "after_structure_change_without_listing_statement": after_change}
    dirent = directory.get(sym) or {}
    checks["CURRENT_LISTING"] = {"ok": bool(dirent) and dirent.get("mic") in mics and dirent.get("etf") == "Y",
                                 "directory_entry": dirent}
    structure = sorted(set(types))
    checks["STRUCTURE"] = {"ok": len(structure) <= 1, "investment_company_types": structure,
                           "by_filing": [(r["filing_date"], r.get("investment_company_type")) for r in arch]}
    pending = []
    reclass = None
    if len(structure) > 1:
        reclass = etf_reclassification(ev, sym, cik, sorted(mics)) if ev is not None else None
        if reclass and reclass["ok"]:
            checks["STRUCTURE"].update(ok=True, resolution="STRUCTURE_RECLASSIFICATION", reclassification=reclass)
        else:
            pending.append(f"STRUCTURE_CHANGE {structure}: the conversion document (share-for-share terms and effective date) "
                           "is not archived; continuity of the listed shares across the conversion is not evidenced"
                           + (f" ({reclass['problems']})" if reclass else ""))
    failed = [k for k, v in checks.items() if not v["ok"] and k != "STRUCTURE"]
    status = "VERIFIED" if not failed and not pending else ("PENDING_EVIDENCE" if not failed else "UNVERIFIED")
    return {"symbol": sym, "cik": cik, "asset_type": "ETF", "status": status, "failed": failed, "pending": pending,
            "checks": checks, "listing_mic": next(iter(mics)) if len(mics) == 1 else None, "ncen": rows,
            "structure_change": reclass}


# ------------------------------------------------------------------------------------------------------ master v4
BOUNDARY_ACTIVE_FROM = IA.BOUNDARY_ACTIVE_FROM


def build_master_v4(*, master_v3: Any, pilot_adj: Mapping[str, Any], adj53: Mapping[str, Any], evidence_sha: str) -> Any:
    from ..universes.security_master import ListingPeriodRecord, PointInTimeSecurityMaster, SymbolMappingRecord

    secs, listings, maps = [], [], []
    done = set()
    for iid, s in master_v3.securities.items():
        a = adj53.get(s.current_ticker.upper())
        if s.source_verified:                       # the 40 pilot identities: carried over unchanged
            secs.append(s)
            listings += [lp for lp in master_v3.listing_history if lp.instrument_id == iid]
            maps += [m for m in master_v3.symbol_mappings if m.instrument_id == iid]
            continue
        if a is None:
            raise ValueError(f"{s.current_ticker}: no v4 adjudication")
        done.add(iid)
        prov = f"{ADJ_VERSION}:{evidence_sha[:16]}:CIK{int(a['cik']):010d}" if a.get("cik") else f"{ADJ_VERSION}:{evidence_sha[:16]}"
        if a["status"] != "VERIFIED":
            secs.append(replace(s, source_provenance=prov, source_verified=False,
                                identity_status="IDENTITY_UNRESOLVED",
                                issuer_id=f"SEC_CIK:{int(a['cik']):010d}" if a.get("cik") else s.issuer_id))
            listings += [lp for lp in master_v3.listing_history if lp.instrument_id == iid]
            maps += [m for m in master_v3.symbol_mappings if m.instrument_id == iid]
            continue
        tl = a["exchange_timeline"]
        issuer = f"SEC_CIK:{int(a['cik']):010d}"
        start = (datetime.fromisoformat(a["listing"]["listing_effective_lower_bound_utc"])
                 if a["listing"]["basis"] == "LISTED_AFTER_BOUNDARY" else BOUNDARY_ACTIVE_FROM)
        secs.append(replace(s, issuer_id=issuer, exchange_mic=tl["current_mic"], listing_effective_utc=start,
                            source_provenance=prov, source_verified=True, identity_status="VERIFIED_PERMANENT_ID"))
        tr = tl.get("transfer")
        pred = a.get("predecessor")
        tc = a.get("ticker_change") or {}
        stated = (tc.get("stated_effective") or {}).get("effective_date")
        if (pred and pred.get("ok") or stated) and tr:
            raise ValueError(f"{s.current_ticker}: a succession or ticker change combined with an exchange transfer "
                             "is not supported")
        if pred and pred.get("ok"):
            sw = ny_midnight(_d(a["succession"]["effective_date"]))
            pissuer = f"SEC_CIK:{int(pred['cik']):010d}"
            listings += [ListingPeriodRecord(iid, pissuer, tl["current_mic"], s.security_type, iid, start, sw, "LISTED",
                                             f"{prov}:CIK{int(pred['cik']):010d}:PREDECESSOR_ISSUER", True),
                         ListingPeriodRecord(iid, issuer, tl["current_mic"], s.security_type, iid, sw, None, "LISTED",
                                             f"{prov}:SUCCESSOR_ISSUER_RULE_12G3", True)]
            maps.append(SymbolMappingRecord(iid, s.current_ticker, tl["current_mic"], start, None, "INITIAL_LISTING", prov))
        elif stated:
            sw = ny_midnight(_d(stated))
            listings.append(ListingPeriodRecord(iid, issuer, tl["current_mic"], s.security_type, iid, start, None, "LISTED",
                                                prov, True))
            maps += [SymbolMappingRecord(iid, tc["old_ticker"], tl["current_mic"], start, sw, "INITIAL_LISTING", prov),
                     SymbolMappingRecord(iid, s.current_ticker, tl["current_mic"], sw, None, "TICKER_CHANGE", prov)]
        elif tr and datetime.fromisoformat(tr["effective_switch_utc"]) > start:
            sw = datetime.fromisoformat(tr["effective_switch_utc"])
            listings += [ListingPeriodRecord(iid, issuer, tr["old_mic"], s.security_type, iid, start, sw, "TRANSFERRED", prov, True),
                         ListingPeriodRecord(iid, issuer, tr["new_mic"], s.security_type, iid, sw, None, "LISTED", prov, True)]
            maps += [SymbolMappingRecord(iid, s.current_ticker, tr["old_mic"], start, sw, "INITIAL_LISTING", prov),
                     SymbolMappingRecord(iid, s.current_ticker, tr["new_mic"], sw, None, "EXCHANGE_TRANSFER", prov)]
        else:
            listings.append(ListingPeriodRecord(iid, issuer, tl["current_mic"], s.security_type, iid, start, None, "LISTED", prov, True))
            maps.append(SymbolMappingRecord(iid, s.current_ticker, tl["current_mic"], start, None, "INITIAL_LISTING", prov))
    return PointInTimeSecurityMaster(securities=secs, listing_history=listings, symbol_mappings=maps,
                                     universe_version=f"{master_v3.universe_version}+{ADJ_VERSION}",
                                     has_verified_historical_listings=all(s.source_verified for s in secs))


def run(*, closure_dir: Path, output_dir: Path) -> Dict[str, Any]:
    from ..universes.security_master import load_security_master_artifacts, persist_security_master_artifacts

    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"{output_dir} already holds files")
    C, R = closure_dir, closure_dir / "security_identity_evidence_remediation_v1"
    archives = {"original": C / "security_identity_evidence_v1", "supplemental": R / "supplemental_sec_archive_v1",
                "directory": R / "exchange_directory_snapshot_v1", "g1": C / "security_identity_evidence_final55_v1",
                "g1supp": C / "security_identity_evidence_final55_supplemental_v1"}
    closure_archives = sorted(C.glob("security_identity_evidence_closure_v*"))   # one per closure network batch
    for n, ca in enumerate(closure_archives, 1):
        archives[f"closure{n}" if n > 1 else "closure"] = ca
    multi = IA.MultiArchive(archives)
    v3_dir = C / "security_identity_adjudication_v3"
    master = load_security_master_artifacts(str(v3_dir / "security_master_v3"), verify_hashes=True)
    pilot_adj = json.loads((v3_dir / "identity_adjudication.json").read_text(encoding="utf-8"))
    items = json.loads((R / "supplemental_sec_urls.json").read_text(encoding="utf-8"))["items"] + \
        json.loads((C / "final55_equity_gap_urls_v1.json").read_text(encoding="utf-8"))["items"]
    for closure_urls in sorted(C.glob("network_batch_*/closure_sec_urls_*.json")):
        items += json.loads(closure_urls.read_text(encoding="utf-8"))["items"]
    pred_ciks: List[int] = []
    for ca in closure_archives:
        for st in sorted(ca.glob("collection_status.*.json")):
            pred_ciks += [int(c) for c in (json.loads(st.read_text(encoding="utf-8")).get("extra_ciks") or {}).get("ciks", {})]
    ev = Evidence(multi, items)
    directory = SI.parse_directories(multi.cached(SI.DIRECTORY_URLS[0]), multi.cached(SI.DIRECTORY_URLS[1]))
    syms = sorted(s.current_ticker for s in master.securities.values() if not s.source_verified)
    base = IA.adjudicate_all(multi=multi, symbols=syms, master=master, supplemental_items=items)
    adj53 = {s: adjudicate_equity(base=v, ev=ev, directory=directory, multi=multi, predecessor_ciks=sorted(set(pred_ciks)))
             for s, v in base["securities"].items()}
    etf = {s: adjudicate_etf(sym=s, cik=c, multi=multi, directory=directory, ev=ev) for s, c in ETF_TRUSTS.items()}
    adj = {"adjudication_version": ADJ_VERSION, "generated_at_utc": datetime.now(UTC).isoformat(),
           "base_rules": IA.ADJ_VERSION, "archives": {k: str(v).replace("\\", "/") for k, v in archives.items()},
           "pilot_40": {"source": str(v3_dir / "identity_adjudication.json").replace("\\", "/"),
                        "sha256": _sha((v3_dir / "identity_adjudication.json").read_bytes()),
                        "counts": pilot_adj["counts"]},
           "equities_53": adj53, "etfs": etf,
           "counts": {"pilot_verified": pilot_adj["counts"]["VERIFIED"],
                      **{f"equities53_{k}": sum(1 for v in adj53.values() if v["status"] == k)
                         for k in ("VERIFIED", "PENDING_EVIDENCE", "UNVERIFIED")},
                      **{f"etf_{k}": sum(1 for v in etf.values() if v["status"] == k) for k in ("VERIFIED", "PENDING_EVIDENCE", "UNVERIFIED")}}}
    blob = json.dumps(adj, indent=2, sort_keys=True, default=str).encode("utf-8")
    new_master = build_master_v4(master_v3=master, pilot_adj=pilot_adj, adj53=adj53, evidence_sha=_sha(blob))
    output_dir.mkdir(parents=True)
    (output_dir / "identity_adjudication_v4.json").write_bytes(blob + b"\n")
    man = persist_security_master_artifacts(new_master, output_dir=str(output_dir / "equity_master"))
    etf_reg = {"registry_version": "etf-benchmark-identity-v1", "policy": "separate ETF universe; never in the common-stock master",
               "records": [{"symbol": s, "cik": f"{v['cik']:010d}", "asset_type": "ETF", "listing_mic": v["listing_mic"],
                            "identity_status": "VERIFIED_PERMANENT_ID" if v["status"] == "VERIFIED" else "IDENTITY_UNRESOLVED",
                            "adjudication_status": v["status"], "pending": v["pending"],
                            "evidence_sha256": sorted(r["sha256"] for r in v["ncen"] if r.get("sha256")),
                            "structure_change": v.get("structure_change")}
                           for s, v in etf.items()]}
    eb = (json.dumps(etf_reg, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (output_dir / "etf_benchmark_registry.json").write_bytes(eb)
    files = sorted(p for p in output_dir.rglob("*") if p.is_file())
    manifest = {"master_version": MASTER_VERSION, "adjudication_version": ADJ_VERSION,
                "supersedes": "security_master_v4 (kept unchanged; v3 also unchanged)",
                "equity_master_content_sha256": man["security_master_content_sha256"],
                "instrument_count": len(new_master.securities) + len(etf), "equity_records": len(new_master.securities),
                "etf_records": len(etf), "counts": adj["counts"],
                "files": {str(p.relative_to(output_dir)).replace("\\", "/"): _sha(p.read_bytes()) for p in files}}
    (output_dir / "security_master_v4_manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Identity closure + security master v4 (offline)")
    ap.add_argument("--closure-dir", default="local_market_data/phase1_closure_v1")
    ap.add_argument("--output-dir", required=True)
    a = ap.parse_args(argv)
    from .b2_2_reclassify import no_network

    with no_network():
        m = run(closure_dir=Path(a.closure_dir), output_dir=Path(a.output_dir))
    print(json.dumps({k: v for k, v in m.items() if k != "files"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
