"""Raw compressed archive storage and SQLite3 / DuckDB / MongoDB loaders with full event logging."""

from __future__ import annotations

import gzip
import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterator

import duckdb
from pymongo import MongoClient

from config import Config, DBEventLogger, sanitize_text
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
    event_logger: DBEventLogger | None = None,
    is_remote: bool = False,
) -> Path:
    """Save compressed raw API responses + metadata under data/raw/{COUNTRY}/{YEAR}/{app_no}/."""
    target = data_dir / "raw" / _validate_country(country) / year / app_number
    target.mkdir(parents=True, exist_ok=True)
    written_bytes = 0
    written_files = 0

    meta = {
        "country": bundle.get("country"),
        "source": bundle.get("source"),
        "raw_app_no": bundle.get("raw_app_no"),
        "discovery": bundle.get("discovery") or {},
        "extra_meta": extra_meta,
    }
    meta_bytes = json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8")
    (target / "meta.json").write_bytes(meta_bytes)
    written_bytes += len(meta_bytes)
    written_files += 1

    if bundle.get("biblio_xml"):
        b = gzip.compress(bundle["biblio_xml"])
        (target / "biblio.xml.gz").write_bytes(b)
        written_bytes += len(b)
        written_files += 1
    if bundle.get("cpc_xml"):
        b = gzip.compress(bundle["cpc_xml"])
        (target / "cpc.xml.gz").write_bytes(b)
        written_bytes += len(b)
        written_files += 1
    if bundle.get("record_json"):
        raw_json = json.dumps(bundle["record_json"], ensure_ascii=False).encode("utf-8")
        b = gzip.compress(raw_json)
        (target / "record.json.gz").write_bytes(b)
        written_bytes += len(b)
        written_files += 1

    for kind, xml_bytes in (bundle.get("fulltext_xmls") or {}).items():
        if xml_bytes:
            b = gzip.compress(xml_bytes)
            (target / f"fulltext_{kind}.xml.gz").write_bytes(b)
            written_bytes += len(b)
            written_files += 1

    if event_logger:
        event_logger.log(
            "RAW_SAVED",
            country=country,
            applicationNumber=app_number,
            storage="remote" if is_remote else "local",
            path=target,
            files=written_files,
            bytes=written_bytes,
        )
    return target


def iter_raw_bundles(
    data_dir: Path, country: str, year: str | None = None
) -> Iterator[dict[str, Any]]:
    """Yield reconstructed raw bundles from local/remote data/raw/ for --mode reparse."""
    base = data_dir / "raw" / _validate_country(country)
    if year:
        base = base / year
    if not base.exists():
        return
    for meta_file in base.rglob("meta.json"):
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

    def __init__(
        self,
        db_dir: Path,
        partition: str = "country_month",
        is_remote: bool = False,
        event_logger: DBEventLogger | None = None,
    ) -> None:
        self.db_dir = db_dir
        self.partition = partition
        self.is_remote = is_remote
        self.event_logger = event_logger
        self._conns: dict[Path, sqlite3.Connection] = {}
        self._ensured_tables: set[tuple[Path, str]] = set()

    def _get_conn(self, country: str, period: str) -> tuple[sqlite3.Connection, str, Path]:
        c = _validate_country(country)
        path = _resolve_db_path(self.db_dir, "sqlite", "sqlite3", self.partition, c, period)
        if path not in self._conns:
            is_new = not path.exists()
            conn = sqlite3.connect(path, timeout=30.0)
            # WAL on SMB/NFS network drives can cause locking/corruption; use DELETE on remote
            journal_mode = "DELETE" if self.is_remote else "WAL"
            conn.execute(f"PRAGMA journal_mode={journal_mode};")
            conn.execute("PRAGMA busy_timeout=30000;")
            self._conns[path] = conn
            if self.event_logger:
                self.event_logger.log(
                    "DB_OPEN",
                    db="sqlite",
                    storage="remote" if self.is_remote else "local",
                    path=path,
                    created=is_new,
                    journal_mode=journal_mode,
                )
        conn = self._conns[path]
        if (path, c) not in self._ensured_tables:
            self._ensure_table(conn, c)
            self._ensured_tables.add((path, c))
            if self.event_logger:
                self.event_logger.log("TABLE_READY", db="sqlite", table=c, path=path)
        return conn, c, path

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

    def exists(self, country: str, period: str, app_number: str) -> bool:
        conn, table, _ = self._get_conn(country, period)
        row = conn.execute(
            f'SELECT 1 FROM "{table}" WHERE applicationNumber = ? LIMIT 1',
            (app_number,),
        ).fetchone()
        return row is not None

    def upsert(
        self,
        country: str,
        period: str,
        canonical: dict[str, Any],
        preserve_existing_images: bool = True,
    ) -> str:
        t0 = time.monotonic()
        conn, table, path = self._get_conn(country, period)
        row = to_sqlite_row(canonical)
        app_no = row["applicationNumber"]
        existed = (
            conn.execute(
                f'SELECT 1 FROM "{table}" WHERE applicationNumber = ? LIMIT 1',
                (app_no,),
            ).fetchone()
            is not None
        )
        action = "UPDATE" if existed else "INSERT"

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
        try:
            conn.execute(sql, [row[c] for c in SQLITE_COLUMNS])
            conn.commit()
        except Exception as exc:
            if self.event_logger:
                self.event_logger.log(
                    "UPSERT_ERROR",
                    level=logging.ERROR,
                    db="sqlite",
                    country=table,
                    period=period,
                    applicationNumber=app_no,
                    action=action,
                    path=path,
                    elapsed_ms=round((time.monotonic() - t0) * 1000, 1),
                    error=str(exc),
                )
            raise

        if self.event_logger:
            self.event_logger.log(
                "UPSERT_OK",
                db="sqlite",
                country=table,
                period=period,
                applicationNumber=app_no,
                action=action,
                path=path,
                elapsed_ms=round((time.monotonic() - t0) * 1000, 1),
            )
        return action

    def close(self) -> None:
        for path, conn in list(self._conns.items()):
            conn.close()
            if self.event_logger:
                self.event_logger.log("DB_CLOSE", db="sqlite", path=path)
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

    def __init__(
        self,
        db_dir: Path,
        partition: str = "country_month",
        is_remote: bool = False,
        event_logger: DBEventLogger | None = None,
    ) -> None:
        self.db_dir = db_dir
        self.partition = partition
        self.is_remote = is_remote
        self.event_logger = event_logger
        self._conns: dict[Path, duckdb.DuckDBPyConnection] = {}
        self._ensured_tables: set[tuple[Path, str]] = set()

    def _get_conn(self, country: str, period: str) -> tuple[duckdb.DuckDBPyConnection, str, Path]:
        c = _validate_country(country)
        path = _resolve_db_path(self.db_dir, "duckdb", "duckdb", self.partition, c, period)
        if path not in self._conns:
            is_new = not path.exists()
            self._conns[path] = duckdb.connect(str(path))
            if self.event_logger:
                self.event_logger.log(
                    "DB_OPEN",
                    db="duckdb",
                    storage="remote" if self.is_remote else "local",
                    path=path,
                    created=is_new,
                )
        conn = self._conns[path]
        if (path, c) not in self._ensured_tables:
            self._ensure_table(conn, c)
            self._ensured_tables.add((path, c))
            if self.event_logger:
                self.event_logger.log("TABLE_READY", db="duckdb", table=c, path=path)
        return conn, c, path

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

    def exists(self, country: str, period: str, app_number: str) -> bool:
        conn, table, _ = self._get_conn(country, period)
        row = conn.execute(
            f'SELECT 1 FROM "{table}" WHERE applicationNumber = ? LIMIT 1',
            [app_number],
        ).fetchone()
        return row is not None

    def upsert(
        self,
        country: str,
        period: str,
        canonical: dict[str, Any],
        preserve_existing_images: bool = True,
    ) -> str:
        t0 = time.monotonic()
        conn, table, path = self._get_conn(country, period)
        row = to_duckdb_row(canonical)
        app_no = row["applicationNumber"]

        existing = conn.execute(
            f'SELECT drawingPath, thumbnailPath FROM "{table}" WHERE applicationNumber = ?',
            [app_no],
        ).fetchone()
        action = "UPDATE" if existing is not None else "INSERT"

        if preserve_existing_images and existing:
            if row["drawingPath"] is None:
                row["drawingPath"] = existing[0]
            if row["thumbnailPath"] is None:
                row["thumbnailPath"] = existing[1]

        cols_sql = ", ".join(DUCKDB_COLUMNS)
        placeholders = ", ".join("?" for _ in DUCKDB_COLUMNS)
        try:
            conn.execute(
                f'INSERT OR REPLACE INTO "{table}" ({cols_sql}) VALUES ({placeholders})',
                [row[c] for c in DUCKDB_COLUMNS],
            )
        except Exception as exc:
            if self.event_logger:
                self.event_logger.log(
                    "UPSERT_ERROR",
                    level=logging.ERROR,
                    db="duckdb",
                    country=table,
                    period=period,
                    applicationNumber=app_no,
                    action=action,
                    path=path,
                    elapsed_ms=round((time.monotonic() - t0) * 1000, 1),
                    error=str(exc),
                )
            raise

        if self.event_logger:
            self.event_logger.log(
                "UPSERT_OK",
                db="duckdb",
                country=table,
                period=period,
                applicationNumber=app_no,
                action=action,
                path=path,
                elapsed_ms=round((time.monotonic() - t0) * 1000, 1),
            )
        return action

    def close(self) -> None:
        for path, conn in list(self._conns.items()):
            conn.close()
            if self.event_logger:
                self.event_logger.log("DB_CLOSE", db="duckdb", path=path)
        self._conns.clear()


# ---------------------------------------------------------------------------
# MongoDB Loader (Country-code collection, Nested JSON Document per patent)
# ---------------------------------------------------------------------------

class MongoDBLoader:
    """Loads Canonical Patent JSON into MongoDB (collection per 2-letter country code)."""

    def __init__(
        self,
        uri: str,
        database: str,
        timeout_ms: int = 5000,
        event_logger: DBEventLogger | None = None,
    ) -> None:
        self.event_logger = event_logger
        self.database_name = database
        self._safe_uri = sanitize_text(uri)
        try:
            self.client = MongoClient(uri, serverSelectionTimeoutMS=timeout_ms)
            self.client.admin.command("ping")
        except Exception as exc:
            if self.event_logger:
                self.event_logger.log(
                    "DB_OPEN_ERROR",
                    level=logging.ERROR,
                    db="mongodb",
                    uri=self._safe_uri,
                    database=database,
                    error=str(exc),
                )
            raise
        self.db = self.client[database]
        self._indexed: set[str] = set()
        if self.event_logger:
            self.event_logger.log(
                "DB_OPEN",
                db="mongodb",
                uri=self._safe_uri,
                database=database,
            )

    def _get_collection(self, country: str):
        c = _validate_country(country)
        coll = self.db[c]
        if c not in self._indexed:
            coll.create_index("app.publicationNumber")
            coll.create_index("app.patentNumber")
            coll.create_index("app.publicationDate")
            self._indexed.add(c)
            if self.event_logger:
                self.event_logger.log(
                    "COLLECTION_READY",
                    db="mongodb",
                    database=getattr(self, "database_name", "PatentDB"),
                    collection=c,
                )
        return coll

    def exists(self, country: str, period: str, app_number: str) -> bool:
        coll = self._get_collection(country)
        return coll.find_one({"_id": app_number}, {"_id": 1}) is not None

    def upsert(
        self,
        country: str,
        period: str,
        canonical: dict[str, Any],
        preserve_existing_images: bool = True,
    ) -> str:
        t0 = time.monotonic()
        c = _validate_country(country)
        coll = self._get_collection(c)
        doc = to_mongo_doc(canonical)
        app_no = doc["_id"]

        existing = coll.find_one({"_id": app_no}, {"image": 1})
        action = "UPDATE" if existing is not None else "INSERT"

        if preserve_existing_images and existing and isinstance(existing.get("image"), dict):
            if doc["image"]["drawingPath"] is None:
                doc["image"]["drawingPath"] = existing["image"].get("drawingPath")
            if doc["image"]["thumbnailPath"] is None:
                doc["image"]["thumbnailPath"] = existing["image"].get("thumbnailPath")

        # PRD Q54: Overflow collection fallback if specification approaches BSON 16MB limit
        est_size = len(json.dumps(doc, ensure_ascii=False).encode("utf-8"))
        if est_size > _MONGO_OVERFLOW_BYTES:
            overflow_coll = self.db[f"{c}_overflow"]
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
            if self.event_logger:
                self.event_logger.log(
                    "MONGO_OVERFLOW",
                    level=logging.WARNING,
                    db="mongodb",
                    country=c,
                    applicationNumber=app_no,
                    overflow_collection=overflow_coll.name,
                    est_bytes=est_size,
                )

        try:
            coll.replace_one({"_id": app_no}, doc, upsert=True)
        except Exception as exc:
            if self.event_logger:
                self.event_logger.log(
                    "UPSERT_ERROR",
                    level=logging.ERROR,
                    db="mongodb",
                    country=c,
                    period=period,
                    applicationNumber=app_no,
                    action=action,
                    collection=f"{getattr(self, 'database_name', 'PatentDB')}.{c}",
                    elapsed_ms=round((time.monotonic() - t0) * 1000, 1),
                    error=str(exc),
                )
            raise

        if self.event_logger:
            self.event_logger.log(
                "UPSERT_OK",
                db="mongodb",
                country=c,
                period=period,
                applicationNumber=app_no,
                action=action,
                collection=f"{getattr(self, 'database_name', 'PatentDB')}.{c}",
                elapsed_ms=round((time.monotonic() - t0) * 1000, 1),
            )
        return action

    def close(self) -> None:
        self.client.close()
        if self.event_logger:
            self.event_logger.log(
                "DB_CLOSE",
                db="mongodb",
                database=getattr(self, "database_name", "PatentDB"),
            )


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
        event_logger: DBEventLogger | None = None,
    ) -> None:
        self.event_logger = event_logger
        normalized = {t.strip().lower() for t in targets}
        if "all" in normalized:
            normalized = {"sqlite", "duckdb", "mongodb"}
        self.loaders: dict[str, Any] = {}
        self.stats: dict[str, dict[str, int]] = {}
        if "sqlite" in normalized:
            self.loaders["sqlite"] = SQLiteLoader(
                config.db_dir,
                partition=partition,
                is_remote=config.db_is_remote,
                event_logger=event_logger,
            )
            self.stats["sqlite"] = {"inserted": 0, "updated": 0, "failed": 0}
        if "duckdb" in normalized:
            self.loaders["duckdb"] = DuckDBLoader(
                config.db_dir,
                partition=partition,
                is_remote=config.db_is_remote,
                event_logger=event_logger,
            )
            self.stats["duckdb"] = {"inserted": 0, "updated": 0, "failed": 0}
        if "mongodb" in normalized:
            self.loaders["mongodb"] = MongoDBLoader(
                config.mongodb_uri,
                config.mongodb_database,
                event_logger=event_logger,
            )
            self.stats["mongodb"] = {"inserted": 0, "updated": 0, "failed": 0}

    def exists_in_all(self, country: str, period: str, app_number: str) -> bool:
        if not self.loaders:
            return False
        return all(
            loader.exists(country, period, app_number) for loader in self.loaders.values()
        )

    def upsert(
        self,
        country: str,
        period: str,
        canonical: dict[str, Any],
        preserve_existing_images: bool = True,
    ) -> None:
        for name, loader in self.loaders.items():
            try:
                action = loader.upsert(
                    country,
                    period,
                    canonical,
                    preserve_existing_images=preserve_existing_images,
                )
                if action == "UPDATE":
                    self.stats[name]["updated"] += 1
                else:
                    self.stats[name]["inserted"] += 1
            except Exception:
                self.stats[name]["failed"] += 1
                raise

    def close(self) -> None:
        for loader in self.loaders.values():
            loader.close()
