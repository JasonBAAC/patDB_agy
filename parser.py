"""Parse KR (KIPRIS) and US (USPTO) raw bundles into the single Canonical Patent JSON."""

from __future__ import annotations

import json
import re
from typing import Any

from lxml import etree

XML_PARSER = etree.XMLParser(recover=True, remove_comments=True, remove_pis=True)

# 30 standard fields in canonical order
SQLITE_COLUMNS = [
    "applicationNumber",
    "applicationType",
    "applicationDate",
    "applicantName",
    "applicantCountry",
    "currentStatus",
    "publicationNumber",
    "publicationDate",
    "patentNumber",
    "grantDate",
    "ptaDays",
    "assigneeName",
    "familyInfo",
    "cpcMain",
    "cpcFurther",
    "cpcSearched",
    "numberOfClaims",
    "numberOfFigures",
    "exemplaryClaim",
    "inventionTitle",
    "abstract",
    "allClaims",
    "rep_ind_Claim",
    "briefSummary",
    "detailedDescription",
    "briefSummaryBackground",
    "briefSummarySummary",
    "drawingPath",
    "thumbnailPath",
    "serialNumber",
]

_DELETED_CLAIM_RE = re.compile(
    r"^(?:삭제|\(?\s*cancel(?:ed|led)\s*\)?|\(?\s*deleted\s*\)?|-|\.)+$",
    re.IGNORECASE,
)
_KR_DEP_CLAIM_RE = re.compile(r"(?:제\s*\d+\s*항|청구항\s*\d+|선행하는\s*항)")
_EN_DEP_CLAIM_RE = re.compile(r"\bclaims?\s+\d+\b|\bpreceding\s+claims?\b", re.IGNORECASE)


def _clean_text(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def _elem_text(elem: etree._Element | None) -> str:
    if elem is None:
        return ""
    return _clean_text("".join(elem.itertext()))


def normalize_date(val: str | None) -> str | None:
    """Normalize '2006.11.29', '20240102', '2024-01-04' -> 'YYYY-MM-DD'."""
    if not val:
        return None
    s = val.strip()
    m = re.match(r"^(\d{4})[.\-/]?(\d{2})[.\-/]?(\d{2})", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None


def normalize_number(country: str, val: str | None) -> str | None:
    """Normalize patent/application number with 2-letter country prefix."""
    if not val:
        return None
    s = val.strip()
    if not s:
        return None
    cleaned = re.sub(r"[\s\-/,]", "", s).upper()
    if not cleaned:
        return None
    prefix = country.upper()
    if cleaned.startswith(prefix):
        return cleaned
    return f"{prefix}{cleaned}"


def _format_para_num(raw_num: str | None, fallback_seq: int) -> str:
    if raw_num:
        cleaned = re.sub(r"[^0-9A-Za-z]", "", raw_num.strip())
        if cleaned.isdigit():
            return f"{int(cleaned):04d}"
        if cleaned:
            return cleaned
    return f"G{fallback_seq:04d}"


def build_paragraph_map(
    elements: list[etree._Element], field_key: str
) -> dict[str, str] | None:
    """Map XML paragraph elements to {f'{field_key}-{num}': text}, using G-prefix when unnumbered."""
    out: dict[str, str] = {}
    gen_seq = 1
    for el in elements:
        txt = _elem_text(el)
        if not txt:
            continue
        raw_num = el.attrib.get("num") or el.attrib.get("n")
        if not raw_num and el.attrib.get("id"):
            m = re.search(r"(\d+[a-zA-Z]?)$", el.attrib["id"])
            if m:
                raw_num = m.group(1)
        if raw_num:
            suffix = _format_para_num(raw_num, gen_seq)
        else:
            suffix = f"G{gen_seq:04d}"
            gen_seq += 1
        key = f"{field_key}-{suffix}"
        # Avoid key collision if duplicate paragraph numbers appear in source XML
        if key in out:
            dup = 2
            while f"{key}_{dup}" in out:
                dup += 1
            key = f"{key}_{dup}"
        out[key] = txt
    return out or None


def is_deleted_claim(text: str) -> bool:
    return bool(_DELETED_CLAIM_RE.match(_clean_text(text)))


def is_dependent_claim(text: str, lang: str, has_claim_ref: bool = False) -> bool:
    if has_claim_ref:
        return True
    if lang == "KR":
        return bool(_KR_DEP_CLAIM_RE.search(text))
    return bool(_EN_DEP_CLAIM_RE.search(text))


def build_claims(
    claim_entries: list[tuple[str | None, str, bool]],
    lang: str,
    exemplary_claim: str | None = None,
) -> tuple[dict[str, str] | None, dict[str, str] | None, int | None]:
    """Build allClaims, rep_ind_Claim, and active numberOfClaims (PRD Q23 & Q60-A)."""
    if not claim_entries:
        return None, None, None

    all_claims: dict[str, str] = {}
    active_claims: list[tuple[str, str, bool]] = []  # (num_str, text, is_dep)
    for idx, (raw_num, text, has_ref) in enumerate(claim_entries, start=1):
        txt = _clean_text(text)
        if not txt:
            continue
        num_key = _format_para_num(raw_num, idx)
        all_claims[f"allClaims-{num_key}"] = txt
        if not is_deleted_claim(txt):
            dep = is_dependent_claim(txt, lang=lang, has_claim_ref=has_ref)
            active_claims.append((num_key, txt, dep))

    if not all_claims:
        return None, None, None

    rep_ind: dict[str, str] | None = None
    # 1. Prefer exemplary claim if provided and active
    if exemplary_claim:
        ex_key = _format_para_num(exemplary_claim, 0)
        for num_key, txt, _ in active_claims:
            if num_key == ex_key:
                rep_ind = {f"rep_ind_Claim-{num_key}": txt}
                break
    # 2. Otherwise first active independent claim
    if rep_ind is None:
        for num_key, txt, dep in active_claims:
            if not dep:
                rep_ind = {f"rep_ind_Claim-{num_key}": txt}
                break
    # 3. Fallback: first active claim if all appeared dependent
    if rep_ind is None and active_claims:
        num_key, txt, _ = active_claims[0]
        rep_ind = {f"rep_ind_Claim-{num_key}": txt}

    return all_claims, rep_ind, len(active_claims)


def _select_fulltext_xml(fulltext_xmls: dict[str, bytes]) -> tuple[str | None, etree._Element | None]:
    """Select GRANT XML first; fall back to PUBLICATION XML (PRD Q4/Q18/Q19)."""
    for kind in ("grant", "publication", "correction", "unknown"):
        raw = fulltext_xmls.get(kind)
        if raw:
            try:
                return kind, etree.fromstring(raw, parser=XML_PARSER)
            except Exception:
                continue
    return None, None


def _parse_kr_status(raw_status: str | None) -> str | None:
    if not raw_status or not raw_status.strip():
        return None
    s = raw_status.strip()
    mapping = {
        "등록": "GRANTED",
        "공개": "PUBLISHED",
        "거절": "REJECTED",
        "소멸": "EXPIRED",
        "포기": "ABANDONED",
        "취하": "WITHDRAWN",
        "무효": "INVALIDATED",
    }
    for k, v in mapping.items():
        if k in s:
            return v
    return s


def parse_kr_bundle(bundle: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Parse KIPRIS Plus bundle into (canonical_patent, extra_metadata)."""
    bib_root = (
        etree.fromstring(bundle["biblio_xml"], parser=XML_PARSER)
        if bundle.get("biblio_xml")
        else None
    )
    bs = bib_root.find(".//biblioSummaryInfo") if bib_root is not None else None

    raw_app = (
        (bs.findtext("applicationNumber") if bs is not None else None)
        or bundle.get("raw_app_no")
    )
    app_number = normalize_number("KR", raw_app)

    applicants: list[str] = []
    applicant_countries: list[str] = []
    if bib_root is not None:
        for ap in bib_root.findall(".//applicantInfo"):
            name = _clean_text(ap.findtext("name"))
            country = _clean_text(ap.findtext("country"))
            if name:
                applicants.append(name)
            if country:
                applicant_countries.append(country)

    family_info: list[dict[str, Any]] = []
    if bib_root is not None:
        for fam in bib_root.findall(".//familyInfo"):
            fnum = _clean_text(fam.findtext("familyApplicationNumber"))
            if fnum:
                family_info.append({"familyApplicationNumber": fnum})

    # CPC from patentCpcInfo (FIX-005: do NOT guess cpcMain/cpcFurther)
    cpc_all: list[dict[str, str]] = []
    if bundle.get("cpc_xml"):
        cpc_root = etree.fromstring(bundle["cpc_xml"], parser=XML_PARSER)
        for node in cpc_root.findall(".//patentCpcInfo"):
            code = _clean_text(node.findtext("CooperativepatentclassificationNumber"))
            cdate = _clean_text(node.findtext("CooperativepatentclassificationDate"))
            if code:
                cpc_all.append({"code": code, "versionDate": cdate})

    # Fulltext XML (Grant prioritized over Publication)
    selected_kind, ft_root = _select_fulltext_xml(bundle.get("fulltext_xmls") or {})

    # Assignee / RightHolder from Grant XML if available
    assignees: list[str] = []
    if ft_root is not None:
        for rh in ft_root.findall(".//KR_RightHolderInformation"):
            org = _clean_text(rh.findtext("KR_ORGName") or rh.findtext("KR_Name"))
            if org and org not in assignees:
                assignees.append(org)

    # Abstract (PRD Q41: plain text String) — supports both PatentCAFDOC and legacy PatentDOC
    abstract_text: str | None = None
    if ft_root is not None:
        ab_el = ft_root.find(".//abstract")
        if ab_el is None:
            ab_el = ft_root.find(".//Abstract")
        if ab_el is not None:
            summary_el = ab_el.find("summary")
            if summary_el is None:
                summary_el = ab_el.find("Summary")
            abstract_text = _elem_text(summary_el if summary_el is not None else ab_el) or None
    if not abstract_text and bib_root is not None:
        ab_el = bib_root.find(".//abstractInfo/astrtCont")
        abstract_text = _elem_text(ab_el) or None

    # Claims (prefer selected fulltext XML, fallback to bibliography claimInfoArray)
    claim_entries: list[tuple[str | None, str, bool]] = []
    if ft_root is not None:
        xml_claims = ft_root.findall(".//claims/claim") or ft_root.findall(".//Claims/Claim")
        for cl in xml_claims:
            cnum = cl.attrib.get("num") or cl.attrib.get("n")
            ctext = _elem_text(cl)
            has_ref = cl.find(".//claim-ref") is not None
            claim_entries.append((cnum, ctext, has_ref))
    if not claim_entries and bib_root is not None:
        for idx, cl in enumerate(bib_root.findall(".//claimInfo/claim"), start=1):
            claim_entries.append((str(idx), _elem_text(cl), False))

    all_claims, rep_ind_claim, active_claim_count = build_claims(claim_entries, lang="KR")
    if active_claim_count is None and bs is not None:
        cc = _clean_text(bs.findtext("claimCount"))
        if cc.isdigit():
            active_claim_count = int(cc)

    # Description sections (supports both modern PatentCAFDOC and legacy PatentDOC XML)
    brief_summary = None
    brief_bg = None
    brief_sum = None
    detailed_desc = None
    num_figures: int | None = None

    if ft_root is not None:
        desc = ft_root.find(".//description")
        if desc is not None:
            tf_ps = desc.findall("./technical-field//p")
            bg_ps = desc.findall("./background-art//p") + desc.findall("./citation-list//p")
            sum_ps = desc.findall("./summary-of-invention//p")
            det_ps = (
                desc.findall("./description-of-drawings//p")
                + desc.findall("./description-of-embodiments//p")
                + desc.findall("./reference-signs-list//p")
            )
            brief_summary = build_paragraph_map(tf_ps, "briefSummary")
            brief_bg = build_paragraph_map(bg_ps, "briefSummaryBackground")
            brief_sum = build_paragraph_map(sum_ps, "briefSummarySummary")
            if det_ps:
                detailed_desc = build_paragraph_map(det_ps, "detailedDescription")
            else:
                all_ps = desc.findall(".//p")
                if all_ps and not (tf_ps or bg_ps or sum_ps):
                    detailed_desc = build_paragraph_map(all_ps, "detailedDescription")
        else:
            app_body = ft_root.find(".//ApplicationBody")
            if app_body is not None:
                bg_ps = app_body.findall(".//BackgroundArt//P")
                sum_ps = app_body.findall(".//AbstractProblem//P") + app_body.findall(".//AdvantageousEffects//P")
                det_ps = app_body.findall(".//DescriptionDrawings//P") + app_body.findall(".//InventionConfiguration//P")
                brief_bg = build_paragraph_map(bg_ps, "briefSummaryBackground")
                brief_sum = build_paragraph_map(sum_ps, "briefSummarySummary")
                detailed_desc = build_paragraph_map(det_ps, "detailedDescription")

        figs = ft_root.findall(".//drawings/figure") or ft_root.findall(".//Drawings/Drawing")
        if figs:
            num_figures = len(figs)

    # Image candidate URLs for optional image download
    image_candidates: dict[str, Any] = {
        "drawingUrls": [],
        "thumbnailUrl": None,
    }
    disc = bundle.get("discovery") or {}
    if disc.get("drawingUrl"):
        image_candidates["drawingUrls"].append(disc["drawingUrl"])
    if disc.get("thumbnailUrl"):
        image_candidates["thumbnailUrl"] = disc["thumbnailUrl"]
    if bib_root is not None:
        img_info = bib_root.find(".//imagePathInfo")
        if img_info is not None:
            lp = _clean_text(img_info.findtext("largePath"))
            sp = _clean_text(img_info.findtext("path"))
            if lp and lp not in image_candidates["drawingUrls"]:
                image_candidates["drawingUrls"].append(lp)
            if sp and not image_candidates["thumbnailUrl"]:
                image_candidates["thumbnailUrl"] = sp

    raw_status = _clean_text(bs.findtext("registerStatus")) if bs is not None else ""
    canonical = {
        "app": {
            "applicationNumber": app_number,
            "applicationType": "PATENT",
            "applicationDate": normalize_date(bs.findtext("applicationDate") if bs is not None else None),
            "applicantName": applicants or None,
            "applicantCountry": applicant_countries or None,
            "currentStatus": _parse_kr_status(raw_status),
            "publicationNumber": normalize_number("KR", bs.findtext("openNumber") if bs is not None else None),
            "publicationDate": normalize_date(bs.findtext("openDate") if bs is not None else None),
            "patentNumber": normalize_number("KR", bs.findtext("registerNumber") if bs is not None else None),
            "grantDate": normalize_date(bs.findtext("registerDate") if bs is not None else None),
            "ptaDays": None,
            "assigneeName": assignees or None,
            "familyInfo": family_info or None,
        },
        "class": {
            # PRD FIX-005 / Q61: Do not guess Main vs Further CPC when KIPRIS doesn't distinguish them
            "cpcMain": None,
            "cpcFurther": None,
            "cpcSearched": None,
        },
        "meta": {
            "numberOfClaims": active_claim_count,
            "numberOfFigures": num_figures,
            "exemplaryClaim": None,
            "inventionTitle": _clean_text(bs.findtext("inventionTitle") if bs is not None else None) or None,
        },
        "specification": {
            "abstract": abstract_text,
            "allClaims": all_claims,
            "rep_ind_Claim": rep_ind_claim,
            "briefSummary": brief_summary,
            "detailedDescription": detailed_desc,
            "briefSummaryBackground": brief_bg,
            "briefSummarySummary": brief_sum,
        },
        "image": {
            "drawingPath": None,
            "thumbnailPath": None,
        },
        # PRD Q72-B: KIPRIS openDate SerialNumber is just page row index, not document serial
        "serialNumber": None,
    }

    extra_meta = {
        "source": "KIPRIS_PLUS",
        "selectedDocumentType": selected_kind,
        "rawStatus": raw_status or None,
        "grantGazetteDate": normalize_date(bs.findtext("publicationDate") if bs is not None else None),
        "cpcAll": cpc_all,
        "imageCandidates": image_candidates,
    }
    return canonical, extra_meta


def _extract_us_cpc_from_xml(
    root: etree._Element,
) -> tuple[list[str] | None, list[str] | None, list[str] | None]:
    """Extract main-cpc, further-cpc, and searched CPCs from USPTO XML."""
    def _fmt_cpc(node: etree._Element) -> str | None:
        sec = _clean_text(node.findtext("section"))
        cls = _clean_text(node.findtext("class"))
        sub = _clean_text(node.findtext("subclass"))
        mg = _clean_text(node.findtext("main-group"))
        sg = _clean_text(node.findtext("subgroup"))
        if sec and cls and sub:
            tail = f" {mg}/{sg}" if mg and sg else (f" {mg}" if mg else "")
            return f"{sec}{cls}{sub}{tail}"
        txt = _elem_text(node)
        return txt or None

    main_cpcs: list[str] = []
    for n in root.findall(".//classifications-cpc/main-cpc/classification-cpc"):
        c = _fmt_cpc(n)
        if c and c not in main_cpcs:
            main_cpcs.append(c)

    further_cpcs: list[str] = []
    for n in root.findall(".//classifications-cpc/further-cpc/classification-cpc"):
        c = _fmt_cpc(n)
        if c and c not in further_cpcs:
            further_cpcs.append(c)

    searched_cpcs: list[str] = []
    for n in root.findall(".//us-field-of-classification-search/classification-cpc-text"):
        c = _elem_text(n)
        if c and c not in searched_cpcs:
            searched_cpcs.append(c)

    return (main_cpcs or None), (further_cpcs or None), (searched_cpcs or None)


def _split_us_description(
    desc: etree._Element,
) -> tuple[dict[str, str] | None, dict[str, str] | None, dict[str, str] | None, dict[str, str] | None]:
    """Split USPTO <description> into background, summary, briefSummary, detailedDescription by headings."""
    bg_els: list[etree._Element] = []
    sum_els: list[etree._Element] = []
    det_els: list[etree._Element] = []

    section = "detailed"
    for child in desc:
        if not isinstance(child.tag, str):
            continue
        tag = child.tag.lower()
        if tag == "heading":
            htxt = _elem_text(child).upper()
            if "BACKGROUND" in htxt or "FIELD OF" in htxt or "RELATED ART" in htxt:
                section = "background"
            elif "SUMMARY" in htxt:
                section = "summary"
            elif "DESCRIPTION" in htxt or "DRAWING" in htxt or "EMBODIMENT" in htxt or "EXAMPLE" in htxt:
                section = "detailed"
            continue
        if tag == "description-of-drawings":
            det_els.extend(child.findall(".//p"))
            continue
        ps = [child] if tag == "p" else child.findall(".//p")
        if section == "background":
            bg_els.extend(ps)
        elif section == "summary":
            sum_els.extend(ps)
        else:
            det_els.extend(ps)

    return (
        None,
        build_paragraph_map(bg_els, "briefSummaryBackground"),
        build_paragraph_map(sum_els, "briefSummarySummary"),
        build_paragraph_map(det_els, "detailedDescription"),
    )


def parse_us_bundle(bundle: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Parse USPTO ODP bundle into (canonical_patent, extra_metadata)."""
    rec = bundle.get("record_json") or {}
    meta = rec.get("applicationMetaData") or {}

    app_number = normalize_number("US", rec.get("applicationNumberText") or bundle.get("raw_app_no"))
    selected_kind, ft_root = _select_fulltext_xml(bundle.get("fulltext_xmls") or {})

    # Applicants (Q62-A: explicit country only)
    applicants: list[str] = []
    applicant_countries: list[str] = []
    for ap in meta.get("applicantBag") or []:
        name = _clean_text(ap.get("applicantNameText"))
        if name:
            applicants.append(name)
        for addr in ap.get("correspondenceAddressBag") or []:
            cc = _clean_text(addr.get("countryCode"))
            if cc:
                applicant_countries.append(cc)
                break

    # Assignees (Q63-C: latest assignment or XML assignee)
    assignees: list[str] = []
    assignments = rec.get("assignmentBag") or []
    if assignments:
        latest = assignments[-1]
        for a in latest.get("assigneeBag") or []:
            aname = _clean_text(a.get("assigneeNameText"))
            if aname and aname not in assignees:
                assignees.append(aname)
    if not assignees and ft_root is not None:
        for a in ft_root.findall(".//assignees/assignee/addressbook/orgname"):
            aname = _elem_text(a)
            if aname and aname not in assignees:
                assignees.append(aname)

    # Family / Continuity (PRD Part 13)
    family_info: list[dict[str, Any]] = []
    raw_self = str(rec.get("applicationNumberText") or "")
    for bag_key, scope_field in (
        ("parentContinuityBag", "parentApplicationNumberText"),
        ("childContinuityBag", "childApplicationNumberText"),
    ):
        for item in rec.get(bag_key) or []:
            parent_no = normalize_number("US", item.get("parentApplicationNumberText"))
            child_no = normalize_number("US", item.get("childApplicationNumberText"))
            is_direct = (
                item.get("childApplicationNumberText") == raw_self
                if bag_key == "parentContinuityBag"
                else item.get("parentApplicationNumberText") == raw_self
            )
            family_info.append(
                {
                    "countryCode": "US",
                    "applicationNumber": normalize_number("US", item.get(scope_field)),
                    "patentNumber": normalize_number("US", item.get("parentPatentNumber") or item.get("childPatentNumber")),
                    "relationshipType": item.get("claimParentageTypeCodeDescriptionText") or "UNKNOWN",
                    "parentApplicationNumber": parent_no,
                    "childApplicationNumber": child_no,
                    "relationshipScope": "DIRECT" if is_direct else "INDIRECT",
                }
            )

    # PTA days
    pta_raw = (rec.get("patentTermAdjustmentData") or {}).get("adjustmentTotalQuantity")
    pta_days = int(pta_raw) if pta_raw is not None and str(pta_raw).lstrip("-").isdigit() else None

    # XML-derived fields
    cpc_main = cpc_further = cpc_searched = None
    abstract_text = None
    all_claims = rep_ind_claim = None
    active_claim_count = None
    num_figures = None
    exemplary_claim = None
    brief_summary = brief_bg = brief_sum = detailed_desc = None
    xml_title = None

    if ft_root is not None:
        cpc_main, cpc_further, cpc_searched = _extract_us_cpc_from_xml(ft_root)
        xml_title = _elem_text(ft_root.find(".//invention-title")) or None
        ab_el = ft_root.find(".//abstract")
        if ab_el is not None:
            abstract_text = _elem_text(ab_el) or None

        ex_el = ft_root.find(".//us-exemplary-claim")
        if ex_el is not None:
            exemplary_claim = _elem_text(ex_el) or None

        nf_el = ft_root.find(".//number-of-figures")
        if nf_el is not None and _elem_text(nf_el).isdigit():
            num_figures = int(_elem_text(nf_el))
        else:
            figs = ft_root.findall(".//drawings/figure")
            if figs:
                num_figures = len(figs)

        claim_entries: list[tuple[str | None, str, bool]] = []
        for cl in ft_root.findall(".//claims/claim"):
            cnum = cl.attrib.get("num") or cl.attrib.get("id")
            ctext = _elem_text(cl)
            has_ref = cl.find(".//claim-ref") is not None
            claim_entries.append((cnum, ctext, has_ref))
        all_claims, rep_ind_claim, active_claim_count = build_claims(
            claim_entries, lang="US", exemplary_claim=exemplary_claim
        )

        desc = ft_root.find(".//description")
        if desc is not None:
            brief_summary, brief_bg, brief_sum, detailed_desc = _split_us_description(desc)

    canonical = {
        "app": {
            "applicationNumber": app_number,
            "applicationType": meta.get("applicationTypeLabelName") or "Utility",
            "applicationDate": normalize_date(meta.get("filingDate")),
            "applicantName": applicants or None,
            "applicantCountry": applicant_countries or None,
            "currentStatus": _clean_text(meta.get("applicationStatusDescriptionText")) or None,
            "publicationNumber": normalize_number("US", meta.get("earliestPublicationNumber")),
            "publicationDate": normalize_date(meta.get("earliestPublicationDate")),
            "patentNumber": normalize_number("US", meta.get("patentNumber")),
            "grantDate": normalize_date(meta.get("grantDate")),
            "ptaDays": pta_days,
            "assigneeName": assignees or None,
            "familyInfo": family_info or None,
        },
        "class": {
            "cpcMain": cpc_main,
            "cpcFurther": cpc_further,
            "cpcSearched": cpc_searched,
        },
        "meta": {
            "numberOfClaims": active_claim_count,
            "numberOfFigures": num_figures,
            "exemplaryClaim": exemplary_claim,
            "inventionTitle": xml_title or _clean_text(meta.get("inventionTitle")) or None,
        },
        "specification": {
            "abstract": abstract_text,
            "allClaims": all_claims,
            "rep_ind_Claim": rep_ind_claim,
            "briefSummary": brief_summary,
            "detailedDescription": detailed_desc,
            "briefSummaryBackground": brief_bg,
            "briefSummarySummary": brief_sum,
        },
        "image": {
            "drawingPath": None,
            "thumbnailPath": None,
        },
        "serialNumber": None,
    }

    extra_meta = {
        "source": "USPTO_ODP",
        "selectedDocumentType": selected_kind,
        "cpcAll": meta.get("cpcClassificationBag") or [],
        "familyCoverage": "US_CONTINUITY",
    }
    return canonical, extra_meta


def parse_bundle(bundle: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    country = (bundle.get("country") or "").upper()
    if country == "US":
        return parse_us_bundle(bundle)
    return parse_kr_bundle(bundle)


def _json_or_none(val: Any) -> str | None:
    if val is None:
        return None
    return json.dumps(val, ensure_ascii=False)


def to_sqlite_row(canonical: dict[str, Any]) -> dict[str, Any]:
    """Flatten Canonical JSON to 30 SQLite3 columns (arrays/objects as JSON strings)."""
    app = canonical["app"]
    cls = canonical["class"]
    meta = canonical["meta"]
    spec = canonical["specification"]
    img = canonical["image"]
    return {
        "applicationNumber": app["applicationNumber"],
        "applicationType": app["applicationType"],
        "applicationDate": app["applicationDate"],
        "applicantName": _json_or_none(app["applicantName"]),
        "applicantCountry": _json_or_none(app["applicantCountry"]),
        "currentStatus": app["currentStatus"],
        "publicationNumber": app["publicationNumber"],
        "publicationDate": app["publicationDate"],
        "patentNumber": app["patentNumber"],
        "grantDate": app["grantDate"],
        "ptaDays": app["ptaDays"],
        "assigneeName": _json_or_none(app["assigneeName"]),
        "familyInfo": _json_or_none(app["familyInfo"]),
        "cpcMain": _json_or_none(cls["cpcMain"]),
        "cpcFurther": _json_or_none(cls["cpcFurther"]),
        "cpcSearched": _json_or_none(cls["cpcSearched"]),
        "numberOfClaims": meta["numberOfClaims"],
        "numberOfFigures": meta["numberOfFigures"],
        "exemplaryClaim": meta["exemplaryClaim"],
        "inventionTitle": meta["inventionTitle"],
        "abstract": spec["abstract"],
        "allClaims": _json_or_none(spec["allClaims"]),
        "rep_ind_Claim": _json_or_none(spec["rep_ind_Claim"]),
        "briefSummary": _json_or_none(spec["briefSummary"]),
        "detailedDescription": _json_or_none(spec["detailedDescription"]),
        "briefSummaryBackground": _json_or_none(spec["briefSummaryBackground"]),
        "briefSummarySummary": _json_or_none(spec["briefSummarySummary"]),
        "drawingPath": _json_or_none(img["drawingPath"]),
        "thumbnailPath": img["thumbnailPath"],
        "serialNumber": canonical["serialNumber"],
    }


def to_duckdb_row(canonical: dict[str, Any]) -> dict[str, Any]:
    """Convert Canonical JSON to 24 DuckDB columns (bibliographic columns + single specification JSON)."""
    app = canonical["app"]
    cls = canonical["class"]
    meta = canonical["meta"]
    img = canonical["image"]
    return {
        "applicationNumber": app["applicationNumber"],
        "applicationType": app["applicationType"],
        "applicationDate": app["applicationDate"],
        "applicantName": app["applicantName"],
        "applicantCountry": app["applicantCountry"],
        "currentStatus": app["currentStatus"],
        "publicationNumber": app["publicationNumber"],
        "publicationDate": app["publicationDate"],
        "patentNumber": app["patentNumber"],
        "grantDate": app["grantDate"],
        "ptaDays": app["ptaDays"],
        "assigneeName": app["assigneeName"],
        "familyInfo": _json_or_none(app["familyInfo"]),
        "cpcMain": cls["cpcMain"],
        "cpcFurther": cls["cpcFurther"],
        "cpcSearched": cls["cpcSearched"],
        "numberOfClaims": meta["numberOfClaims"],
        "numberOfFigures": meta["numberOfFigures"],
        "exemplaryClaim": meta["exemplaryClaim"],
        "inventionTitle": meta["inventionTitle"],
        "specification": _json_or_none(canonical["specification"]),
        "drawingPath": img["drawingPath"],
        "thumbnailPath": img["thumbnailPath"],
        "serialNumber": canonical["serialNumber"],
    }


def to_mongo_doc(canonical: dict[str, Any]) -> dict[str, Any]:
    """Build MongoDB Document with _id = applicationNumber and exact PRD nested structure."""
    doc = {
        "_id": canonical["app"]["applicationNumber"],
        "app": canonical["app"],
        "class": canonical["class"],
        "meta": canonical["meta"],
        "specification": canonical["specification"],
        "image": canonical["image"],
        "serialNumber": canonical["serialNumber"],
    }
    return doc


def extract_partition_year(canonical: dict[str, Any]) -> str:
    """Derive 4-digit partition year from publicationDate -> applicationDate -> grantDate."""
    app = canonical["app"]
    for field in ("publicationDate", "applicationDate", "grantDate"):
        d = app.get(field)
        if d and len(d) >= 4 and d[:4].isdigit():
            return d[:4]
    return "unknown"


def extract_partition_month(canonical: dict[str, Any]) -> str:
    """Derive 6-digit partition YYYYMM from publicationDate -> applicationDate -> grantDate."""
    app = canonical["app"]
    for field in ("publicationDate", "applicationDate", "grantDate"):
        d = app.get(field)
        if not d:
            continue
        digits = re.sub(r"[^0-9]", "", str(d))
        if len(digits) >= 6:
            return digits[:6]
    return "unknown"
