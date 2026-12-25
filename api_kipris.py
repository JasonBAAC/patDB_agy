"""KIPRIS Plus API client for KR (and extensible non-US) patent collection."""

from __future__ import annotations

import logging
import re
import time
from datetime import date, timedelta
from typing import Any

import requests
from lxml import etree

from config import Config, sanitize_text

logger = logging.getLogger(__name__)

XML_PARSER = etree.XMLParser(recover=True, remove_comments=True, remove_pis=True)

ENDPOINTS = {
    "open_date": "http://plus.kipris.or.kr/openapi/rest/patUtiModInfoSearchSevice/openDateSearchInfo",
    "biblio": "http://plus.kipris.or.kr/kipo-api/kipi/patUtiModInfoSearchSevice/getBibliographyDetailInfoSearch",
    "cpc": "http://plus.kipris.or.kr/openapi/rest/patUtiModInfoSearchSevice/patentCpcInfo",
    "fulltext": "http://plus.kipris.or.kr/openapi/rest/patUtiModInfoSearchSevice/patentFullTextFileInfo",
}


class KiprisClient:
    """Minimal HTTP client for KIPRIS Plus REST APIs."""

    def __init__(self, config: Config) -> None:
        if not config.kipris_api_key:
            raise ValueError("KIPRIS_ACCESS_KEY is missing in .env")
        self.api_key = config.kipris_api_key
        self.timeout = config.api_timeout
        self.max_retries = config.api_max_retries
        self.min_interval = 1.0 / max(config.kipris_rps, 1.0)
        self._last_call = 0.0
        self.session = requests.Session()

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_call
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_call = time.monotonic()

    def _get(self, url: str, params: dict[str, Any] | None = None) -> bytes:
        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
                resp.raise_for_status()
                return resp.content
            except Exception as exc:
                last_err = exc
                logger.warning(
                    "KIPRIS request failed (attempt %d/%d): %s",
                    attempt,
                    self.max_retries,
                    sanitize_text(str(exc)),
                )
                if attempt < self.max_retries:
                    time.sleep(min(2**attempt, 10))
        raise RuntimeError(f"KIPRIS request failed: {sanitize_text(str(last_err))}")

    @staticmethod
    def clean_app_no(app_no: str) -> str:
        """Convert 'KR10-2006-0118886' or '10-2006-0118886' -> '1020060118886'."""
        cleaned = re.sub(r"[^0-9]", "", app_no)
        return cleaned

    @staticmethod
    def is_kr_patent(app_no: str) -> bool:
        """Exclude utility models (prefix 20); keep KR patents (prefix 10)."""
        cleaned = KiprisClient.clean_app_no(app_no)
        return cleaned.startswith("10")

    def search_by_open_date(
        self, date_from: date, date_to: date, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Discover KR patent applications published between date_from and date_to (inclusive)."""
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        cur = date_from
        while cur <= date_to:
            ymd = cur.strftime("%Y%m%d")
            docs_start = 1
            while True:
                content = self._get(
                    ENDPOINTS["open_date"],
                    params={"openDate": ymd, "docsStart": docs_start, "accessKey": self.api_key},
                )
                root = etree.fromstring(content, parser=XML_PARSER)
                total = int((root.findtext(".//TotalSearchCount") or "0").strip() or "0")
                items = root.findall(".//PatentUtilityInfo")
                if not items:
                    break
                for item in items:
                    raw_app = (item.findtext("ApplicationNumber") or "").strip()
                    clean = self.clean_app_no(raw_app)
                    if not clean or not self.is_kr_patent(clean) or clean in seen:
                        continue
                    seen.add(clean)
                    results.append(
                        {
                            "applicationNumber": clean,
                            "openDate": (item.findtext("OpeningDate") or "").strip(),
                            "drawingUrl": (item.findtext("DrawingPath") or "").strip() or None,
                            "thumbnailUrl": (item.findtext("ThumbnailPath") or "").strip() or None,
                        }
                    )
                    if limit and len(results) >= limit:
                        return results
                docs_start += len(items)
                if docs_start > total:
                    break
            cur += timedelta(days=1)
        return results

    def get_biblio_xml(self, app_no: str) -> bytes:
        clean = self.clean_app_no(app_no)
        return self._get(
            ENDPOINTS["biblio"],
            params={"applicationNumber": clean, "ServiceKey": self.api_key},
        )

    def get_cpc_xml(self, app_no: str) -> bytes:
        clean = self.clean_app_no(app_no)
        return self._get(
            ENDPOINTS["cpc"],
            params={"applicationNumber": clean, "accessKey": self.api_key},
        )

    @staticmethod
    def _identify_kr_xml_type(xml_bytes: bytes) -> str:
        """Identify KR fulltext XML kind from its root/document tags (never by API order)."""
        try:
            root = etree.fromstring(xml_bytes, parser=XML_PARSER)
        except Exception:
            return "UNKNOWN"
        tag = (root.tag or "").lower()
        if "register" in tag:
            return "GRANT"
        if "open" in tag:
            return "PUBLICATION"
        if "correct" in tag:
            return "CORRECTION"
        if root.find(".//KR_RegisterNumber") is not None:
            return "GRANT"
        if root.find(".//KR_OpenNumber") is not None:
            return "PUBLICATION"
        return "UNKNOWN"

    def get_fulltext_xmls(self, app_no: str) -> dict[str, bytes]:
        """Download XML fulltext files (skip PDFs) and classify each as GRANT / PUBLICATION / etc."""
        clean = self.clean_app_no(app_no)
        content = self._get(
            ENDPOINTS["fulltext"],
            params={"applicationNumber": clean, "accessKey": self.api_key},
        )
        root = etree.fromstring(content, parser=XML_PARSER)
        infos = root.findall(".//fullTextFileInfo") + root.findall(".//filePathInfo")
        out: dict[str, bytes] = {}
        for idx, info in enumerate(infos, start=1):
            doc_name = (info.findtext("docName") or "").strip()
            path = (info.findtext("path") or "").strip()
            if not path or not doc_name.lower().endswith(".xml"):
                continue
            try:
                xml_bytes = self._get(path)
            except Exception as exc:
                logger.warning("Failed to download KR XML for %s: %s", clean, sanitize_text(str(exc)))
                continue
            kind = self._identify_kr_xml_type(xml_bytes)
            key = kind.lower()
            if key in out:
                key = f"{key}_{idx}"
            out[key] = xml_bytes
        return out

    def fetch_bundle(
        self, app_no: str, discovery: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Fetch bibliography, CPC, and fulltext XMLs for a single KR application."""
        clean = self.clean_app_no(app_no)
        biblio_xml = self.get_biblio_xml(clean)
        try:
            cpc_xml = self.get_cpc_xml(clean)
        except Exception as exc:
            logger.warning("CPC fetch failed for %s: %s", clean, sanitize_text(str(exc)))
            cpc_xml = b""
        try:
            fulltext_xmls = self.get_fulltext_xmls(clean)
        except Exception as exc:
            logger.warning("Fulltext fetch failed for %s: %s", clean, sanitize_text(str(exc)))
            fulltext_xmls = {}

        return {
            "country": "KR",
            "source": "KIPRIS_PLUS",
            "raw_app_no": clean,
            "discovery": discovery or {},
            "biblio_xml": biblio_xml,
            "cpc_xml": cpc_xml,
            "fulltext_xmls": fulltext_xmls,
        }
