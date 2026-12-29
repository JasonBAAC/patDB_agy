"""Unit and integration tests for PatentDB parser, raw archive, and DB loaders."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import duckdb

from config import sanitize_text
from db_loader import (
    DuckDBLoader,
    MongoDBLoader,
    SQLiteLoader,
    iter_raw_bundles,
    save_raw_bundle,
)
from parser import (
    SQLITE_COLUMNS,
    extract_partition_month,
    extract_partition_year,
    parse_bundle,
    to_mongo_doc,
)

SAMPLE_KR_BIBLIO = b"""<?xml version="1.0" encoding="UTF-8"?>
<response><body><item>
  <biblioSummaryInfoArray><biblioSummaryInfo>
    <applicationNumber>10-2014-0022331</applicationNumber>
    <applicationDate>2014.02.25</applicationDate>
    <openNumber>10-2015-0100456</openNumber>
    <openDate>2015.09.02</openDate>
    <registerNumber>10-1567890-0000</registerNumber>
    <registerDate>2015.11.04</registerDate>
    <publicationDate>2015.11.10</publicationDate>
    <registerStatus>\xeb\x93\xb1\xeb\xa1\x9d</registerStatus>
    <claimCount>2</claimCount>
    <inventionTitle>\xec\x8a\xa4\xed\x85\x8c\xec\x9d\xb8\xeb\xa0\x88\xec\x8a\xa4 \xed\x8c\x90\xeb\x84\xac \xeb\x8f\x84\xec\x83\x89\xec\x9e\xa5\xec\xb9\x98</inventionTitle>
  </biblioSummaryInfo></biblioSummaryInfoArray>
  <applicantInfoArray><applicantInfo>
    <name>\xec\x83\x81\xec\x9a\xb0\xea\xb8\x88\xec\x86\x8d(\xec\xa3\xbc)</name>
    <country>\xeb\x8c\x80\xed\x95\x9c\xeb\xaf\xbc\xea\xb5\xad</country>
  </applicantInfo></applicantInfoArray>
  <abstractInfoArray><abstractInfo>
    <astrtCont>\xec\x84\x9c\xec\xa7\x80 \xec\xb4\x88\xeb\xa1\x9d</astrtCont>
  </abstractInfo></abstractInfoArray>
</item></body></response>
"""

SAMPLE_KR_CPC = b"""<?xml version="1.0" encoding="UTF-8"?>
<response><body><items>
  <patentCpcInfo>
    <CooperativepatentclassificationNumber>H04L 1/0009</CooperativepatentclassificationNumber>
    <CooperativepatentclassificationDate>(2013.01)</CooperativepatentclassificationDate>
  </patentCpcInfo>
  <patentCpcInfo>
    <CooperativepatentclassificationNumber>H04W 72/042</CooperativepatentclassificationNumber>
    <CooperativepatentclassificationDate>(2013.01)</CooperativepatentclassificationDate>
  </patentCpcInfo>
</items></body></response>
"""

SAMPLE_KR_GRANT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<KR_RegisterPatent>
  <KR_Bibliographic>
    <KR_RightHolder>
      <KR_RightHolderInformation><KR_ORGName>상우금속 (주)</KR_ORGName></KR_RightHolderInformation>
    </KR_RightHolder>
  </KR_Bibliographic>
  <PatentCAFDOC>
    <description>
      <technical-field><p num="0001">기술분야 문단입니다.</p></technical-field>
      <background-art><p num="0002">배경기술 문단입니다.</p></background-art>
      <summary-of-invention><p num="0007">발명의 요약 문단입니다.</p></summary-of-invention>
      <description-of-embodiments>
        <p num="0022">실시예 1 설명입니다.</p>
        <p>문단번호가 없는 문단입니다.</p>
      </description-of-embodiments>
    </description>
    <claims>
      <claim num="1">삭제</claim>
      <claim num="2">이송장치를 포함하는 스테인레스 판넬 도색장치.</claim>
      <claim num="3">제2항에 있어서, 세척부를 더 포함하는 도색장치.</claim>
    </claims>
    <abstract><summary><p num="0001a">등록공보 요약입니다.</p></summary></abstract>
    <drawings><figure num="1"/><figure num="2"/></drawings>
  </PatentCAFDOC>
</KR_RegisterPatent>
""".encode("utf-8")

SAMPLE_US_RECORD: dict[str, Any] = {
    "applicationNumberText": "18045436",
    "applicationMetaData": {
        "applicationTypeLabelName": "Utility",
        "filingDate": "2023-03-15",
        "earliestPublicationNumber": "US20230366018A1",
        "earliestPublicationDate": "2023-11-16",
        "patentNumber": "12000000",
        "grantDate": "2024-06-04",
        "applicationStatusDescriptionText": "Patented Case",
        "inventionTitle": "Battery Thermal Control System",
        "applicantBag": [
            {
                "applicantNameText": "Example Energy Corp.",
                "correspondenceAddressBag": [{"countryCode": "US"}],
            }
        ],
        "cpcClassificationBag": ["H01M 10/613", "H01M 10/655"],
    },
    "patentTermAdjustmentData": {"adjustmentTotalQuantity": 45},
    "assignmentBag": [
        {"assigneeBag": [{"assigneeNameText": "Example Energy Holdings Inc."}]}
    ],
    "parentContinuityBag": [
        {
            "parentApplicationNumberText": "17006669",
            "childApplicationNumberText": "18045436",
            "parentPatentNumber": "11466319",
            "claimParentageTypeCodeDescriptionText": "CONTINUATION",
        }
    ],
}

SAMPLE_US_GRANT_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<us-patent-grant>
  <us-bibliographic-data-grant>
    <invention-title>Battery Thermal Control System</invention-title>
    <classifications-cpc>
      <main-cpc>
        <classification-cpc>
          <section>H</section><class>01</class><subclass>M</subclass>
          <main-group>10</main-group><subgroup>613</subgroup>
        </classification-cpc>
      </main-cpc>
      <further-cpc>
        <classification-cpc>
          <section>H</section><class>01</class><subclass>M</subclass>
          <main-group>10</main-group><subgroup>655</subgroup>
        </classification-cpc>
      </further-cpc>
    </classifications-cpc>
    <us-field-of-classification-search>
      <classification-cpc-text>H01M 10/613</classification-cpc-text>
    </us-field-of-classification-search>
    <number-of-figures>3</number-of-figures>
    <us-exemplary-claim>1</us-exemplary-claim>
  </us-bibliographic-data-grant>
  <abstract><p id="p-0001" num="0000">A battery cooling system is disclosed.</p></abstract>
  <description>
    <heading level="1">BACKGROUND OF THE INVENTION</heading>
    <?in-line-formulae description="In-line Formulae" end="lead"?>
    <p id="p-0002" num="0001">Conventional batteries overheat.</p>
    <?in-line-formulae description="In-line Formulae" end="tail"?>
    <heading level="1">SUMMARY OF THE INVENTION</heading>
    <p id="p-0003" num="0002">The present invention solves overheating.</p>
    <heading level="1">DETAILED DESCRIPTION</heading>
    <p id="p-0004" num="0003">FIG. 1 shows the thermal manifold.</p>
  </description>
  <claims>
    <claim id="CLM-00001" num="00001"><claim-text>1. A battery cooling system comprising a manifold.</claim-text></claim>
    <claim id="CLM-00002" num="00002"><claim-text>2. The system of <claim-ref idref="CLM-00001">claim 1</claim-ref>, further comprising a pump.</claim-text></claim>
    <claim id="CLM-00003" num="00003"><claim-text>(canceled)</claim-text></claim>
  </claims>
</us-patent-grant>
"""


def test_parse_kr_bundle_rules() -> None:
    bundle = {
        "country": "KR",
        "source": "KIPRIS_PLUS",
        "raw_app_no": "1020140022331",
        "biblio_xml": SAMPLE_KR_BIBLIO,
        "cpc_xml": SAMPLE_KR_CPC,
        "fulltext_xmls": {"grant": SAMPLE_KR_GRANT_XML},
    }
    canonical, extra = parse_bundle(bundle)
    assert canonical["app"]["applicationNumber"] == "KR1020140022331"
    assert canonical["app"]["publicationDate"] == "2015-09-02"
    assert canonical["app"]["grantDate"] == "2015-11-04"
    assert canonical["app"]["currentStatus"] == "GRANTED"
    assert canonical["app"]["assigneeName"] == ["상우금속 (주)"]
    # FIX-005: KIPRIS CPC main/further must not be guessed
    assert canonical["class"]["cpcMain"] is None
    assert canonical["class"]["cpcFurther"] is None
    assert len(extra["cpcAll"]) == 2
    # Deleted claim kept in allClaims, active count = 2, rep_ind_Claim = claim 2
    assert canonical["meta"]["numberOfClaims"] == 2
    assert canonical["meta"]["numberOfFigures"] == 2
    assert canonical["specification"]["allClaims"]["allClaims-0001"] == "삭제"
    assert list(canonical["specification"]["rep_ind_Claim"].keys()) == ["rep_ind_Claim-0002"]
    assert canonical["specification"]["abstract"] == "등록공보 요약입니다."
    assert "detailedDescription-0022" in canonical["specification"]["detailedDescription"]
    assert "detailedDescription-G0001" in canonical["specification"]["detailedDescription"]


def test_parse_us_bundle_rules() -> None:
    bundle = {
        "country": "US",
        "source": "USPTO_ODP",
        "raw_app_no": "18045436",
        "record_json": SAMPLE_US_RECORD,
        "fulltext_xmls": {"grant": SAMPLE_US_GRANT_XML},
    }
    canonical, extra = parse_bundle(bundle)
    assert canonical["app"]["applicationNumber"] == "US18045436"
    assert canonical["app"]["ptaDays"] == 45
    assert canonical["app"]["assigneeName"] == ["Example Energy Holdings Inc."]
    assert canonical["app"]["familyInfo"][0]["relationshipScope"] == "DIRECT"
    assert canonical["class"]["cpcMain"] == ["H01M 10/613"]
    assert canonical["class"]["cpcFurther"] == ["H01M 10/655"]
    assert canonical["class"]["cpcSearched"] == ["H01M 10/613"]
    assert canonical["meta"]["numberOfClaims"] == 2  # excludes canceled claim 3
    assert canonical["meta"]["numberOfFigures"] == 3
    assert canonical["meta"]["exemplaryClaim"] == "1"
    assert "allClaims-0003" in canonical["specification"]["allClaims"]
    assert "rep_ind_Claim-0001" in canonical["specification"]["rep_ind_Claim"]
    assert "briefSummaryBackground-0001" in canonical["specification"]["briefSummaryBackground"]
    assert "briefSummarySummary-0002" in canonical["specification"]["briefSummarySummary"]
    assert "detailedDescription-0003" in canonical["specification"]["detailedDescription"]
    assert extract_partition_year(canonical) == "2023"
    assert extract_partition_month(canonical) == "202311"
    assert extra["familyCoverage"] == "US_CONTINUITY"


def test_sqlite_duckdb_and_raw_roundtrip(tmp_path: Path) -> None:
    bundle = {
        "country": "US",
        "source": "USPTO_ODP",
        "raw_app_no": "18045436",
        "record_json": SAMPLE_US_RECORD,
        "fulltext_xmls": {"grant": SAMPLE_US_GRANT_XML},
    }
    canonical, extra = parse_bundle(bundle)
    year = extract_partition_year(canonical)
    period = extract_partition_month(canonical)

    # Save and reload raw archive
    save_raw_bundle(tmp_path / "data", "US", year, canonical["app"]["applicationNumber"], bundle, extra)
    reloaded = list(iter_raw_bundles(tmp_path / "data", "US", year=year))
    assert len(reloaded) == 1
    assert reloaded[0]["raw_app_no"] == "18045436"
    assert "grant" in reloaded[0]["fulltext_xmls"]

    # SQLite3 loader (default country_month -> patent_US_202311.sqlite3) + image preservation
    sq = SQLiteLoader(tmp_path / "db")
    canonical["image"] = {"drawingPath": ["data/images/US/2023/US18045436/drawing_0001.png"], "thumbnailPath": "data/images/US/2023/US18045436/thumbnail.png"}
    sq.upsert("US", period, canonical, preserve_existing_images=False)
    canonical_no_img = json.loads(json.dumps(canonical))
    canonical_no_img["image"] = {"drawingPath": None, "thumbnailPath": None}
    sq.upsert("US", period, canonical_no_img, preserve_existing_images=True)
    assert sq.exists("US", period, "US18045436")
    sq.close()

    sqlite_file = tmp_path / "db" / "sqlite" / "patent_US_202311.sqlite3"
    with sqlite3.connect(sqlite_file) as conn:
        cols = [r[1] for r in conn.execute('PRAGMA table_info("US")').fetchall()]
        assert cols == SQLITE_COLUMNS
        row = conn.execute('SELECT applicationNumber, thumbnailPath, detailedDescription FROM "US"').fetchone()
        assert row[0] == "US18045436"
        assert row[1] == "data/images/US/2023/US18045436/thumbnail.png"
        assert "detailedDescription-0003" in json.loads(row[2])

    # DuckDB loader (default country_month -> patent_US_202311.duckdb) + specification JSON query
    dk = DuckDBLoader(tmp_path / "db")
    dk.upsert("US", period, canonical, preserve_existing_images=False)
    dk.upsert("US", period, canonical_no_img, preserve_existing_images=True)
    assert dk.exists("US", period, "US18045436")
    dk.close()

    duck_file = tmp_path / "db" / "duckdb" / "patent_US_202311.duckdb"
    dconn = duckdb.connect(str(duck_file))
    drow = dconn.execute(
        'SELECT applicationNumber, thumbnailPath, json_extract_string(specification, \'$.abstract\') FROM "US"'
    ).fetchone()
    dconn.close()
    assert drow[0] == "US18045436"
    assert drow[1] == "data/images/US/2023/US18045436/thumbnail.png"
    assert drow[2] == "A battery cooling system is disclosed."

    # Also verify optional country_year partition still works when explicitly chosen
    dk_yr = DuckDBLoader(tmp_path / "db", partition="country_year")
    dk_yr.upsert("US", period, canonical)
    dk_yr.close()
    assert (tmp_path / "db" / "duckdb" / "patent_US_2023.duckdb").exists()


def test_mongo_doc_structure_and_upsert_logic() -> None:
    bundle = {
        "country": "US",
        "source": "USPTO_ODP",
        "raw_app_no": "18045436",
        "record_json": SAMPLE_US_RECORD,
        "fulltext_xmls": {"grant": SAMPLE_US_GRANT_XML},
    }
    canonical, _ = parse_bundle(bundle)
    doc = to_mongo_doc(canonical)
    assert doc["_id"] == "US18045436"
    assert set(doc.keys()) == {"_id", "app", "class", "meta", "specification", "image", "serialNumber"}

    # Fake in-memory MongoDB collection to test MongoDBLoader.upsert without a live daemon
    class _FakeColl:
        def __init__(self, name: str) -> None:
            self.name = name
            self.store: dict[str, dict[str, Any]] = {}
            self.indexes: list[str] = []

        def create_index(self, field: str) -> None:
            self.indexes.append(field)

        def find_one(self, query: dict[str, Any], projection: dict[str, Any] | None = None):
            return self.store.get(query["_id"])

        def replace_one(self, query: dict[str, Any], document: dict[str, Any], upsert: bool = False):
            self.store[query["_id"]] = document

    class _FakeDB(dict):
        def __getitem__(self, name: str) -> _FakeColl:
            if name not in self:
                super().__setitem__(name, _FakeColl(name))
            return super().__getitem__(name)

    loader = MongoDBLoader.__new__(MongoDBLoader)
    loader.db = _FakeDB()
    loader._indexed = set()
    loader.event_logger = None
    loader.database_name = "PatentDB"

    canonical["image"] = {"drawingPath": ["p1.png"], "thumbnailPath": "t1.png"}
    assert loader.upsert("US", "202311", canonical, preserve_existing_images=False) == "INSERT"
    canonical2 = json.loads(json.dumps(canonical))
    canonical2["image"] = {"drawingPath": None, "thumbnailPath": None}
    assert loader.upsert("US", "202311", canonical2, preserve_existing_images=True) == "UPDATE"

    saved = loader.db["US"].store["US18045436"]
    assert saved["image"]["thumbnailPath"] == "t1.png"
    assert loader.exists("US", "2023", "US18045436")


def test_sanitize_secret_params() -> None:
    msg = "GET http://plus.kipris.or.kr/x?accessKey=SECRET123&ServiceKey=KEY456&arg=TOK789"
    clean = sanitize_text(msg)
    assert "SECRET123" not in clean
    assert "KEY456" not in clean
    assert "TOK789" not in clean


def test_streaming_date_helpers_and_retry_reset(tmp_path: Path, monkeypatch) -> None:
    from datetime import date
    from api_kipris import KiprisClient
    from api_uspto import UsptoClient
    from config import Config
    from main import record_failure

    # 1. KR weekend skip (2024-01-05 Fri .. 2024-01-08 Mon -> skips Sat 6, Sun 7)
    days = list(KiprisClient.iter_open_dates(date(2024, 1, 5), date(2024, 1, 8), skip_weekends=True))
    assert days == [date(2024, 1, 5), date(2024, 1, 8)]

    # 2. US weekly chunks (10 days with chunk_days=7 -> 7 days + 3 days)
    chunks = list(UsptoClient.iter_date_chunks(date(2024, 1, 1), date(2024, 1, 10), chunk_days=7))
    assert chunks == [(date(2024, 1, 1), date(2024, 1, 7)), (date(2024, 1, 8), date(2024, 1, 10))]

    # 3. KIPRIS retry + session reset on ConnectionResetError(104)
    cfg = Config(
        kipris_api_key="dummy",
        uspto_api_key="dummy",
        mongodb_uri="mongodb://localhost:27017",
        mongodb_database="PatentDB",
        data_dir=tmp_path / "data",
        db_dir=tmp_path / "db",
        log_dir=tmp_path / "logs",
        api_max_retries=3,
        kipris_rps=100.0,
    )
    client = KiprisClient(cfg)
    monkeypatch.setattr("api_kipris.time.sleep", lambda _: None)

    calls = {"n": 0, "resets": 0}
    orig_reset = client._reset_session

    def _counting_reset() -> None:
        calls["resets"] += 1
        orig_reset()

    class _Resp:
        content = b"<ok/>"

        def raise_for_status(self) -> None:
            return None

    class _FakeSession:
        def get(self, *a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionResetError(104, "Connection reset by peer")
            return _Resp()

        def close(self) -> None:
            return None

    client._new_session = _FakeSession  # type: ignore[method-assign]
    client._reset_session = _counting_reset  # type: ignore[method-assign]
    client.session = _FakeSession()  # type: ignore[assignment]

    assert client._get("http://example.invalid") == b"<ok/>"
    assert calls["n"] == 2
    assert calls["resets"] == 1

    # 4. Failed record logging masks secrets
    record_failure(
        tmp_path / "data",
        "KR",
        "discovery",
        "2024-01-02",
        RuntimeError("boom accessKey=MYSECRET"),
    )
    logged = json.loads((tmp_path / "data" / "failed.jsonl").read_text(encoding="utf-8").strip())
    assert logged["country"] == "KR"
    assert "MYSECRET" not in logged["error"]


def test_remote_storage_fallback_and_db_event_logging(tmp_path: Path) -> None:
    from config import Config, DBEventLogger, resolve_storage_dir, setup_logging
    from db_loader import MultiDBLoader

    # 1. Reachable remote path -> uses remote
    remote_root = tmp_path / "nas_share"
    remote_root.mkdir()
    res_ok = resolve_storage_dir(remote_root / "db", tmp_path / "local_db", label="db")
    assert res_ok.is_remote is True
    assert res_ok.path == remote_root / "db"

    # 2. Unmounted / unreachable Linux /mnt path -> falls back to local
    res_fb = resolve_storage_dir(
        Path("/mnt/patdb_unmounted_test_share/db"),
        tmp_path / "local_db_fb",
        label="db",
    )
    assert res_fb.is_remote is False
    assert res_fb.path == tmp_path / "local_db_fb"
    assert "fallback" in res_fb.reason

    # 3. Full DB lifecycle logging (DB_OPEN, TABLE_READY, RAW_SAVED, INSERT -> UPDATE, DB_CLOSE)
    log_dir = tmp_path / "logs"
    log_file = setup_logging(log_dir)
    event_logger = DBEventLogger(log_dir, run_id="test-run-1")

    cfg = Config(
        kipris_api_key="dummy",
        uspto_api_key="dummy",
        mongodb_uri="mongodb://admin:supersecret@localhost:27017",
        mongodb_database="PatentDB",
        data_dir=remote_root / "data",
        db_dir=remote_root / "db",
        log_dir=log_dir,
        data_is_remote=True,
        db_is_remote=True,
    )
    bundle = {
        "country": "US",
        "source": "USPTO_ODP",
        "raw_app_no": "18045436",
        "record_json": SAMPLE_US_RECORD,
        "fulltext_xmls": {"grant": SAMPLE_US_GRANT_XML},
    }
    canonical, extra = parse_bundle(bundle)
    save_raw_bundle(
        cfg.data_dir,
        "US",
        "2023",
        "US18045436",
        bundle,
        extra,
        event_logger=event_logger,
        is_remote=True,
    )

    loader = MultiDBLoader(cfg, targets=["sqlite", "duckdb"], partition="country_month", event_logger=event_logger)
    loader.upsert("US", "202311", canonical)  # INSERT
    loader.upsert("US", "202311", canonical)  # UPDATE
    assert loader.stats["sqlite"] == {"inserted": 1, "updated": 1, "failed": 0}
    assert loader.stats["duckdb"] == {"inserted": 1, "updated": 1, "failed": 0}
    loader.close()

    # Check credential masking in sanitize_text
    assert "supersecret" not in sanitize_text(cfg.mongodb_uri)

    # Verify structured JSONL events
    events = [
        json.loads(line)
        for line in (log_dir / "db_load_events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    event_types = [e["event"] for e in events]
    assert "RAW_SAVED" in event_types
    assert "DB_OPEN" in event_types
    assert "TABLE_READY" in event_types
    assert "UPSERT_OK" in event_types
    assert "DB_CLOSE" in event_types

    sqlite_open = next(e for e in events if e["event"] == "DB_OPEN" and e["db"] == "sqlite")
    assert sqlite_open["storage"] == "remote"
    assert sqlite_open["journal_mode"] == "DELETE"

    upsert_actions = [(e["db"], e["action"]) for e in events if e["event"] == "UPSERT_OK"]
    assert ("sqlite", "INSERT") in upsert_actions
    assert ("sqlite", "UPDATE") in upsert_actions
    assert ("duckdb", "INSERT") in upsert_actions
    assert ("duckdb", "UPDATE") in upsert_actions
    assert log_file.exists()


def test_uspto_413_adaptive_split_and_slim_fallback(tmp_path: Path) -> None:
    from datetime import date
    from api_uspto import SEARCH_FIELDS, SEARCH_FIELDS_SLIM, UsptoClient
    from config import Config

    cfg = Config(
        kipris_api_key="dummy",
        uspto_api_key="dummy",
        mongodb_uri="mongodb://localhost:27017",
        mongodb_database="PatentDB",
        data_dir=tmp_path / "data",
        db_dir=tmp_path / "db",
        log_dir=tmp_path / "logs",
        uspto_rps=100.0,
    )
    client = UsptoClient(cfg)

    seen_calls: list[tuple[int, int, list[str]]] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict[str, Any] | None = None) -> None:
            self.status_code = status_code
            self._payload = payload or {}
            self.text = "413"

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self) -> dict[str, Any]:
            return self._payload

    all_records = [
        {"applicationNumberText": "18000001"},
        {"applicationNumberText": "18000002"},
        {"applicationNumberText": "18000003"},
    ]

    class _FakeSession:
        def request(self, method: str, url: str, **kwargs: Any):
            body = kwargs["json"]
            off = body["pagination"]["offset"]
            lim = body["pagination"]["limit"]
            fields = body["fields"]
            seen_calls.append((off, lim, fields))
            # Simulate 413 when limit > 1 at offset 0, AND 413 even at limit=1 unless slim fields
            if off == 0 and (lim > 1 or "assignmentBag" in fields):
                return _FakeResp(413)
            return _FakeResp(
                200,
                {
                    "count": len(all_records),
                    "patentFileWrapperDataBag": all_records[off : off + lim],
                },
            )

        def close(self) -> None:
            return None

    client.session = _FakeSession()  # type: ignore[assignment]
    pages = list(
        client.iter_search_pages_by_pub_date(
            date(2024, 2, 1), date(2024, 2, 7), page_size=4
        )
    )
    collected = [r["applicationNumberText"] for bag, _, _ in pages for r in bag]
    assert collected == ["18000001", "18000002", "18000003"]
    # Verify sequence: (0, 4, full) -> 413 -> (0, 2, full) -> 413 -> (0, 1, full) -> 413 -> (0, 1, slim) -> OK!
    assert seen_calls[0] == (0, 4, SEARCH_FIELDS)
    assert seen_calls[1] == (0, 2, SEARCH_FIELDS)
    assert seen_calls[2] == (0, 1, SEARCH_FIELDS)
    assert seen_calls[3] == (0, 1, SEARCH_FIELDS_SLIM)
    # Next page recovers full SEARCH_FIELDS
    assert seen_calls[4][2] == SEARCH_FIELDS

