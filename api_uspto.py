"""USPTO Open Data Portal (ODP) API client for US Utility Patent collection."""

from __future__ import annotations

import logging
import random
import re
import ssl
import time
from datetime import date, timedelta
from typing import Any, Iterator

import requests
from requests.adapters import HTTPAdapter

from config import Config, sanitize_text

logger = logging.getLogger(__name__)

SEARCH_URL = "https://api.uspto.gov/api/v1/patent/applications/search"
APP_URL_TMPL = "https://api.uspto.gov/api/v1/patent/applications/{app_no}"


class _CorporateTLSAdapter(HTTPAdapter):
    """HTTPAdapter keeping full CERT_REQUIRED verification with optional custom CA/SECLEVEL."""

    def __init__(self, ca_bundle: str | None, seclevel: int | None, **kwargs: Any) -> None:
        self._ca_bundle = ca_bundle
        self._seclevel = seclevel
        super().__init__(**kwargs)

    def _build_ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=self._ca_bundle)
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        if self._seclevel is not None:
            ctx.set_ciphers(f"DEFAULT:@SECLEVEL={self._seclevel}")
        return ctx

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["ssl_context"] = self._build_ssl_context()
        return super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["ssl_context"] = self._build_ssl_context()
        return super().proxy_manager_for(*args, **kwargs)


class UsptoClient:
    """Resilient minimal HTTP client for USPTO ODP Patent File Wrapper API."""

    def __init__(self, config: Config, rps_override: float | None = None) -> None:
        if not config.uspto_api_key:
            raise ValueError("USPTO_API_KEY is missing in .env")
        self.api_key = config.uspto_api_key
        self.timeout = (10, config.api_timeout)
        self.max_retries = config.api_max_retries
        self.ssl_ca_bundle = config.ssl_ca_bundle
        self.ssl_seclevel = config.ssl_seclevel
        rps = rps_override if rps_override is not None else config.uspto_rps
        self.min_interval = 1.0 / max(rps, 0.2)
        self._last_call = 0.0
        self.session = self._new_session()

    def _new_session(self) -> requests.Session:
        sess = requests.Session()
        if self.ssl_ca_bundle or self.ssl_seclevel is not None:
            sess.mount(
                "https://",
                _CorporateTLSAdapter(self.ssl_ca_bundle, self.ssl_seclevel),
            )
            if self.ssl_ca_bundle:
                sess.verify = self.ssl_ca_bundle
        sess.headers.update(
            {
                "X-API-KEY": self.api_key,
                "Accept": "application/json",
                "User-Agent": "PatentDB/0.1",
            }
        )
        return sess

    def _reset_session(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass
        self.session = self._new_session()

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_call
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_call = time.monotonic()

    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            try:
                resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
                if resp.status_code in (401, 403):
                    raise PermissionError(
                        f"USPTO ODP authentication failed ({resp.status_code}): {resp.text[:200]}"
                    )
                resp.raise_for_status()
                return resp
            except PermissionError:
                raise
            except Exception as exc:
                last_err = exc
                logger.warning(
                    "USPTO request failed (attempt %d/%d): %s",
                    attempt,
                    self.max_retries,
                    sanitize_text(str(exc)),
                )
                self._reset_session()
                if attempt < self.max_retries:
                    backoff = min(2**attempt, 30) + random.uniform(0.2, 1.0)
                    time.sleep(backoff)
        raise RuntimeError(f"USPTO request failed: {sanitize_text(str(last_err))}")

    @staticmethod
    def clean_app_no(app_no: str) -> str:
        """Convert 'US 18/045,436' or 'US18045436' -> '18045436'."""
        return re.sub(r"[^0-9]", "", app_no)

    @staticmethod
    def iter_date_chunks(
        date_from: date, date_to: date, chunk_days: int = 7
    ) -> Iterator[tuple[date, date]]:
        """Split a date range into inclusive chunks of at most chunk_days days."""
        step = max(1, chunk_days)
        cur = date_from
        while cur <= date_to:
            end = min(cur + timedelta(days=step - 1), date_to)
            yield cur, end
            cur = end + timedelta(days=1)

    def search_by_pub_date(
        self,
        date_from: date,
        date_to: date,
        limit: int | None = None,
        page_size: int = 100,
    ) -> list[dict[str, Any]]:
        """Discover US Utility Patents by earliestPublicationDate (PRD FIX-001)."""
        records: list[dict[str, Any]] = []
        offset = 0
        while True:
            req_limit = min(page_size, limit - len(records)) if limit else page_size
            payload = {
                "q": "",
                "filters": [
                    {
                        "name": "applicationMetaData.applicationTypeLabelName",
                        "value": ["Utility"],
                    }
                ],
                "rangeFilters": [
                    {
                        "field": "applicationMetaData.earliestPublicationDate",
                        "valueFrom": date_from.isoformat(),
                        "valueTo": date_to.isoformat(),
                    }
                ],
                "pagination": {"offset": offset, "limit": req_limit},
            }
            resp = self._request("POST", SEARCH_URL, json=payload)
            data = resp.json()
            bag = data.get("patentFileWrapperDataBag") or []
            if not bag:
                break
            records.extend(bag)
            total = int(data.get("count") or 0)
            offset += len(bag)
            if (limit and len(records) >= limit) or offset >= total:
                break
        return records[:limit] if limit else records

    def get_application(self, app_no: str) -> dict[str, Any]:
        """Fetch a single US application record by applicationNumberText."""
        clean = self.clean_app_no(app_no)
        resp = self._request("GET", APP_URL_TMPL.format(app_no=clean))
        data = resp.json()
        bag = data.get("patentFileWrapperDataBag") or []
        if bag:
            return bag[0]
        if isinstance(data, dict) and data.get("applicationNumberText"):
            return data
        raise LookupError(f"US application not found: {clean}")

    def download_xml(self, uri: str) -> bytes:
        resp = self._request("GET", uri, headers={"Accept": "application/xml, */*"})
        return resp.content

    def fetch_bundle(self, record: dict[str, Any]) -> dict[str, Any]:
        """Download grant and/or publication XMLs referenced in a USPTO ODP record."""
        raw_app = self.clean_app_no(str(record.get("applicationNumberText") or ""))
        fulltext_xmls: dict[str, bytes] = {}
        for kind, meta_key in (
            ("grant", "grantDocumentMetaData"),
            ("publication", "pgpubDocumentMetaData"),
        ):
            uri = (record.get(meta_key) or {}).get("fileLocationURI")
            if not uri:
                continue
            try:
                fulltext_xmls[kind] = self.download_xml(uri)
            except Exception as exc:
                logger.warning("USPTO %s XML download failed for %s: %s", kind, raw_app, sanitize_text(str(exc)))

        return {
            "country": "US",
            "source": "USPTO_ODP",
            "raw_app_no": raw_app,
            "record_json": record,
            "fulltext_xmls": fulltext_xmls,
        }
