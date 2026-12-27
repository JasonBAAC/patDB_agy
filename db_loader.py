"""Raw compressed archive storage and SQLite3 / DuckDB / MongoDB loaders."""

from __future__ import annotations

import gzip
import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterator

import duckdb
from pymongo import MongoClient

from config import Config
from parser import SQLITE_COLUMNS, to_duckdb_row, to_mongo_doc, to_sqlite_row

logger = logging.getLogger(__name__)

_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_MONGO_OVERFLOW_BYTES = 15 * 1024 * 1024  # 15MB safety threshold (BSON limit is 16MB)


def _validate_country(country: str) -> str:
    c = country.strip().upper()
    if not _COUNTRY_RE.match(c):
        raise ValueError(f"Invalid 2-letter country code: {country!r}")
    return c


# ---------------------------------------------------------------------------
# Raw Compressed Archive (supports --mode reparse without calling APIs again)
# ---------------------------------------------------------------------------

def save_raw_bundle(
    data_dir: Path,
    country: str,
    year: str,
    app_number: str,
    bundle: dict[str, Any],
    extra_meta: dict[str, Any],
) -> Path:
    """Save compressed raw API responses + metadata under data/raw/{COUNTRY}/{YEAR}/{app_no}/."""
    target = data_dir / "raw" / _validate_country(country) / year / app_number
    target.mkdir(parents=True, exist_ok=True)

    meta = {
        "country": bundle.get("country"),
        "source": bundle.get("source"),
        "raw_app_no": bundle.get("raw_app_no"),
        "discovery": bundle.get("discovery") or {},
        "extra_meta": extra_meta,
    }
    (target / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    if bundle.get("biblio_xml"):
        (target / "biblio.xml.gz").write_bytes(gzip.compress(bundle["biblio_xml"]))
    if bundle.get("cpc_xml"):
        (target / "cpc.xml.gz").write_bytes(gzip.compress(bundle["cpc_xml"]))
    if bundle.get("record_json"):
        raw_json = json.dumps(bundle["record_json"], ensure_ascii=False).encode("utf-8")
        (target / "record.json.gz").write_bytes(gzip.compress(raw_json))

    for kind, xml_bytes in (bundle.get("fulltext_xmls") or {}).items():
        if xml_bytes:
            (target / f"fulltext_{kind}.xml.gz").write_bytes(gzip.compress(xml_bytes))

    return target


def iter_raw_bundles(
    data_dir: Path, country: str, year: str | None = None
) -> Iterator[dict[str, Any]]:
    """Yield reconstructed raw bundles from local data/raw/ for --mode reparse."""
    base = data_dir / "raw" / _validate_country(country)
    if year:
        base = base / year
    if not base.exists():
        return
    for meta_file in sorted(base.rglob("meta.json")):
        folder = meta_file.parent
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        bundle: dict[str, Any] = {
            "country": meta.get("country", country.upper()),
            "source": meta.get("source"),
            "raw_app_no": meta.get("raw_app_no"),
            "discovery": meta.get("discovery") or {},
            "fulltext_xmls": {},
        }
        bib_gz = folder / "biblio.xml.gz"
        if bib_gz.exists():
            bundle["biblio_xml"] = gzip.decompress(bib_gz.read_bytes())
        cpc_gz = folder / "cpc.xml.gz"
        if cpc_gz.exists():
            bundle["cpc_xml"] = gzip.decompress(cpc_gz.read_bytes())
        rec_gz = folder / "record.json.gz"
        if rec_gz.exists():
            bundle["record_json"] = json.loads(
                gzip.decompress(rec_gz.read_bytes()).decode("utf-8")
            )
        for ft_gz in sorted(folder.glob("fulltext_*.xml.gz")):
            kind = ft_gz.name[len("fulltext_") : -len(".xml.gz")]
            bundle["fulltext_xmls"][kind] = gzip.decompress(ft_gz.read_bytes())
        yield bundle


# ---------------------------------------------------------------------------
# Partition Path Helper
# ---------------------------------------------------------------------------

def _resolve_db_path(
    db_dir: Path, engine: str, ext: str, partition: str, country: str, period: str
) -> Path:
    c = _validate_country(country)
    p = partition.lower()
    clean_period = re.sub(r"[^0-9]", "", period or "")
    if p == "single":
        path = db_dir / f"patent.{ext}"
    elif p == "country":
        path = db_dir / engine / f"patent_{c}.{ext}"
    elif p == "country_month":
        ym = clean_period[:6] if len(clean_period) >= 6 else (period or "unknown")
        path = db_dir / engine / f"patent_{c}_{ym}.{ext}"
    elif p == "country_year":
        yr = clean_period[:4] if len(clean_period) >= 4 else (period or "unknown")
        path = db_dir / engine / f"patent_{c}_{yr}.{ext}"
    else:
        raise ValueError(f"Unsupported partition mode: {partition}")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# SQLite3 Loader (30 flat columns per Country table)
# ---------------------------------------------------------------------------

class SQLiteLoader:
    """Loads Canonical Patent JSON into SQLite3 (30 columns, country-code table)."""

    def __init__(self, db_dir: Path, partition: str = "country_month") -> None:
        self.db_dir = db_dir
        self.partition = partition
        self._conns: dict[Path, sqlite3.Connection] = {}
        self._ensured_tables: set[tuple[Path, str]] = set()

    def _get_conn(self, country: str, period: str) -> tuple[sqlite3.Connection, str]:
        c = _validate_country(country)
        path = _resolve_db_path(self.db_dir, "sqlite", "sqlite3", self.partition, c, period)
        if path not in self._conns:
            conn = sqlite3.connect(path)
            conn.execute("PRAGMA journal_mode=WAL;")
            self._conns[path] = conn
        conn = self._conns[path]
        if (path, c) not in self._ensured_tables:
            self._ensure_table(conn, c)
            self._ensured_tables.add((path, c))
        return conn, c

    @staticmethod
    def _ensure_table(conn: sqlite3.Connection, table: str) -> None:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS "{table}" (
                applicationNumber TEXT PRIMARY KEY NOT NULL,
                applicationType TEXT,
                applicationDate TEXT,
                applicantName TEXT,
                applicantCountry TEXT,
                currentStatus TEXT,
                publicationNumber TEXT,
                publicationDate TEXT,
                patentNumber TEXT,
                grantDate TEXT,
                ptaDays INTEGER,
                assigneeName TEXT,
                familyInfo TEXT,
                cpcMain TEXT,
                cpcFurther TEXT,
                cpcSearched TEXT,
                numberOfClaims INTEGER,
                numberOfFigures INTEGER,
                exemplaryClaim TEXT,
                inventionTitle TEXT,
                abstract TEXT,
                allClaims TEXT,
                rep_ind_Claim TEXT,
                briefSummary TEXT,
                detailedDescription TEXT,
                briefSummaryBackground TEXT,
                briefSummarySummary TEXT,
                drawingPath TEXT,
                thumbnailPath TEXT,
                serialNumber TEXT
            )
            """
        )
        for col in ("publicationNumber", "patentNumber", "publicationDate", "applicationDate"):
            conn.execute(
                f'CREATE INDEX IF NOT EXISTS "idx_{table}_{col}" ON "{table}" ({col})'
            )
        conn.commit()

    def exists(self, country: str, year: str, app_number: str) -> bool:
        conn, table = self._get_conn(country, year)
        row = conn.execute(
            f'SELECT 1 FROM "{table}" WHERE applicationNumber = ? LIMIT 1',
            (app_number,),
        ).fetchone()
        return row is not None

    def upsert(
        self,
        country: str,
        year: str,
        canonical: dict[str, Any],
        preserve_existing_images: bool = True,
    ) -> None:
        conn, table = self._get_conn(country, year)
        row = to_sqlite_row(canonical)

        cols_sql = ", ".join(SQLITE_COLUMNS)
        placeholders = ", ".join("?" for _ in SQLITE_COLUMNS)
        update_parts = []
        for col in SQLITE_COLUMNS[1:]:
            if preserve_existing_images and col in ("drawingPath", "thumbnailPath"):
                update_parts.append(f"{col} = COALESCE(excluded.{col}, \"{table}\".{col})")
            else:
                update_parts.append(f"{col} = excluded.{col}")
        sql = (
            f'INSERT INTO "{table}" ({cols_sql}) VALUES ({placeholders}) '
            f'ON CONFLICT(applicationNumber) DO UPDATE SET {", ".join(update_parts)}'
        )
        conn.execute(sql, [row[c] for c in SQLITE_COLUMNS])
        conn.commit()

    def close(self) -> None:
        for conn in self._conns.values():
            conn.close()
        self._conns.clear()


# ---------------------------------------------------------------------------
# DuckDB Loader (24 columns: biblio columns + single specification JSON column)
# ---------------------------------------------------------------------------

DUCKDB_COLUMNS = [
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
    "specification",
    "drawingPath",
    "thumbnailPath",
    "serialNumber",
]


class DuckDBLoader:
    """Loads Canonical Patent JSON into DuckDB (24 columns, specification as JSON)."""

    def __init__(self, db_dir: Path, partition: str = "country_month") -> None:
        self.db_dir = db_dir
        self.partition = partition
        self._conns: dict[Path, duckdb.DuckDBPyConnection] = {}
        self._ensured_tables: set[tuple[Path, str]] = set()

    def _get_conn(self, country: str, period: str) -> tuple[duckdb.DuckDBPyConnection, str]:
        c = _validate_country(country)
        path = _resolve_db_path(self.db_dir, "duckdb", "duckdb", self.partition, c, period)
        if path not in self._conns:
            self._conns[path] = duckdb.connect(str(path))
        conn = self._conns[path]
        if (path, c) not in self._ensured_tables:
            self._ensure_table(conn, c)
            self._ensured_tables.add((path, c))
        return conn, c

    @staticmethod
    def _ensure_table(conn: duckdb.DuckDBPyConnection, table: str) -> None:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS "{table}" (
                applicationNumber VARCHAR PRIMARY KEY,
                applicationType VARCHAR,
                applicationDate DATE,
                applicantName VARCHAR[],
                applicantCountry VARCHAR[],
                currentStatus VARCHAR,
                publicationNumber VARCHAR,
                publicationDate DATE,
                patentNumber VARCHAR,
                grantDate DATE,
                ptaDays INTEGER,
                assigneeName VARCHAR[],
                familyInfo JSON,
                cpcMain VARCHAR[],
                cpcFurther VARCHAR[],
                cpcSearched VARCHAR[],
                numberOfClaims INTEGER,
                numberOfFigures INTEGER,
                exemplaryClaim VARCHAR,
                inventionTitle VARCHAR,
                specification JSON,
                drawingPath VARCHAR[],
                thumbnailPath VARCHAR,
                serialNumber VARCHAR
            )
            """
        )

    def exists(self, country: str, year: str, app_number: str) -> bool:
        conn, table = self._get_conn(country, year)
        row = conn.execute(
            f'SELECT 1 FROM "{table}" WHERE applicationNumber = ? LIMIT 1',
            [app_number],
        ).fetchone()
        return row is not None

    def upsert(
        self,
        country: str,
        year: str,
        canonical: dict[str, Any],
        preserve_existing_images: bool = True,
    ) -> None:
        conn, table = self._get_conn(country, year)
        row = to_duckdb_row(canonical)

        if preserve_existing_images and (
            row["drawingPath"] is None or row["thumbnailPath"] is None
        ):
            existing = conn.execute(
                f'SELECT drawingPath, thumbnailPath FROM "{table}" WHERE applicationNumber = ?',
                [row["applicationNumber"]],
            ).fetchone()
            if existing:
                if row["drawingPath"] is None:
                    row["drawingPath"] = existing[0]
                if row["thumbnailPath"] is None:
                    row["thumbnailPath"] = existing[1]

        cols_sql = ", ".join(DUCKDB_COLUMNS)
        placeholders = ", ".join("?" for _ in DUCKDB_COLUMNS)
        conn.execute(
            f'INSERT OR REPLACE INTO "{table}" ({cols_sql}) VALUES ({placeholders})',
            [row[c] for c in DUCKDB_COLUMNS],
        )

    def close(self) -> None:
        for conn in self._conns.values():
            conn.close()
        self._conns.clear()


# ---------------------------------------------------------------------------
# MongoDB Loader (Country-code collection, Nested JSON Document per patent)
# ---------------------------------------------------------------------------

class MongoDBLoader:
    """Loads Canonical Patent JSON into MongoDB (collection per 2-letter country code)."""

    def __init__(self, uri: str, database: str, timeout_ms: int = 5000) -> None:
        self.client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms)
        # Verify server reachability eagerly so failures surface clearly
        self.client.admin.command("ping")
        self.db = self.client[database]
        self._indexed: set[str] = set()

    def _get_collection(self, country: str):
        c = _validate_country(country)
        coll = self.db[c]
        if c not in self._indexed:
            coll.create_index("app.publicationNumber")
            coll.create_index("app.patentNumber")
            coll.create_index("app.publicationDate")
            self._indexed.add(c)
        return coll

    def exists(self, country: str, year: str, app_number: str) -> bool:
        coll = self._get_collection(country)
        return coll.find_one({"_id": app_number}, {"_id": 1}) is not None

    def upsert(
        self,
        country: str,
        year: str,
        canonical: dict[str, Any],
        preserve_existing_images: bool = True,
    ) -> None:
        coll = self._get_collection(country)
        doc = to_mongo_doc(canonical)
        app_no = doc["_id"]

        if preserve_existing_images and (
            doc["image"]["drawingPath"] is None or doc["image"]["thumbnailPath"] is None
        ):
            existing = coll.find_one({"_id": app_no}, {"image": 1})
            if existing and isinstance(existing.get("image"), dict):
                if doc["image"]["drawingPath"] is None:
                    doc["image"]["drawingPath"] = existing["image"].get("drawingPath")
                if doc["image"]["thumbnailPath"] is None:
                    doc["image"]["thumbnailPath"] = existing["image"].get("thumbnailPath")

        # PRD Q54: Overflow collection fallback if specification approaches BSON 16MB limit
        est_size = len(json.dumps(doc, ensure_ascii=False).encode("utf-8"))
        if est_size > _MONGO_OVERFLOW_BYTES:
            overflow_coll = self.db[f"{_validate_country(country)}_overflow"]
            overflow_coll.replace_one(
                {"_id": app_no},
                {"_id": app_no, "specification": doc["specification"]},
                upsert=True,
            )
            doc["specification"] = {
                "_overflow": True,
                "collection": overflow_coll.name,
                "refId": app_no,
            }

        coll.replace_one({"_id": app_no}, doc, upsert=True)

    def close(self) -> None:
        self.client.close()


# ---------------------------------------------------------------------------
# Unified Multi-DB Facade
# ---------------------------------------------------------------------------

class MultiDBLoader:
    """Dispatches Canonical Patent JSON to any selected subset of SQLite3, DuckDB, MongoDB."""

    def __init__(
        self,
        config: Config,
        targets: list[str],
        partition: str = "country_month",
    ) -> None:
        normalized = {t.strip().lower() for t in targets}
        if "all" in normalized:
            normalized = {"sqlite", "duckdb", "mongodb"}
        self.loaders: dict[str, Any] = {}
        if "sqlite" in normalized:
            self.loaders["sqlite"] = SQLiteLoader(config.db_dir, partition=partition)
        if "duckdb" in normalized:
            self.loaders["duckdb"] = DuckDBLoader(config.db_dir, partition=partition)
        if "mongodb" in normalized:
            self.loaders["mongodb"] = MongoDBLoader(
                config.mongodb_uri, config.mongodb_database
            )

    def exists_in_all(self, country: str, year: str, app_number: str) -> bool:
        if not self.loaders:
            return False
        return all(
            loader.exists(country, year, app_number) for loader in self.loaders.values()
        )

    def upsert(
        self,
        country: str,
        year: str,
        canonical: dict[str, Any],
        preserve_existing_images: bool = True,
    ) -> None:
        for loader in self.loaders.values():
            loader.upsert(
                country,
                year,
                canonical,
                preserve_existing_images=preserve_existing_images,
            )

    def close(self) -> None:
        for loader in self.loaders.values():
            loader.close()
