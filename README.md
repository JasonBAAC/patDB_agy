# patDB_agy — Minimal Patent Literature Database Builder

특허문헌(서지정보, 청구항, 명세서 본문, 도면)을 **KIPRIS Plus** 및 **USPTO ODP** API에서 수집해 표준 Canonical JSON으로 정규화하고, **SQLite3 / DuckDB / MongoDB**에 적재하는 최소 Python 파이프라인입니다.

## 모듈 구조

| 파일 | 역할 |
|---|---|
| `main.py` | CLI 진입점 (`argparse`로 국가·기간·번호·DB·분할·이미지 옵션 제어) |
| `config.py` | `.env` 로드, 기본 경로, 로그 마스킹, SSD 잔여 용량 안전장치 |
| `api_kipris.py` | KIPRIS Plus 연동 (공개일 검색, 서지상세, CPC, 전문 XML / 실용신안 제외) |
| `api_uspto.py` | USPTO ODP 연동 (`earliestPublicationDate` 검색, 전문 XML 다운로드) |
| `parser.py` | 표준 30개 필드 & Canonical JSON 파싱 (문단번호 키 조합, `G` prefix, 삭제항/독립항 규칙, CPC 규칙) |
| `db_loader.py` | 원본 압축 보관(`data/raw/`) + SQLite3(30컬럼) / DuckDB(24컬럼+JSON) / MongoDB(Nested Doc) Upsert |
| `image_handler.py` | `--image yes\|no\|ask` 도면·썸네일 PNG 선택 수집 |

## 설치 및 환경 설정

```bash
pip install -r requirements.txt
cp .env.example .env
# .env에 KIPRIS_ACCESS_KEY, USPTO_API_KEY, MONGODB_URI 입력
```

## 사용 예시 (CLI Arguments)

```bash
# 1) 특정 기간 KR/US 특허를 SQLite3 + DuckDB + MongoDB에 적재 (기본: COUNTRY_MONTH 월단위 분할 `patent_KR_202612.duckdb`, 이미지 제외)
python main.py --country KR US --from 2024-01-02 --to 2024-01-05 --db all

# 2) SQLite3와 DuckDB만 선택 적재 + 국가별 최대 10건 테스트
python main.py --country KR --from 2024-01-02 --to 2024-01-02 --db sqlite duckdb --limit 10

# 3) 특정 출원번호 지정 적재 (도면 포함)
python main.py --country KR --app-no 1020140022331 1020060118886 --db sqlite duckdb --image yes

# 4) Discovery 건수만 사전 확인 (DB 미적재)
python main.py --country KR --from 2024-01-02 --to 2024-01-02 --dry-run

# 5) 저장된 원본 압축 파일(data/raw/)을 API 재호출 없이 DB에 재파싱/재적재
python main.py --country KR --mode reparse --db sqlite duckdb mongodb

# 6) 이미 적재된 건 건너뛰기(재개) + 속도 조절 + 단일 DB 파일 모드
python main.py --country KR --from 2024-01-01 --to 2024-01-31 --db sqlite --partition single --skip-existing --rps 5
```

## 장기 수집 안정성 기능
* **일/주 단위 스트리밍 수집**: KR은 일 단위(주말 자동 스킵, `--include-weekends`로 포함 가능), US는 7일 청크(`--chunk-days`)로 Discovery 즉시 수집·DB 적재합니다.
* **자동 세션 리셋 & 백오프 재시도**: `ConnectionResetError(104)` / `ReadTimeout` 발생 시 HTTP 세션을 재생성하고 지수 백오프(기본 5회, timeout 60초)로 복구합니다.
* **실패 격리**: 개별 날짜·특허가 끝내 실패해도 전체 작업을 중단하지 않고 `data/failed.jsonl`에 기록 후 다음 건으로 진행합니다.

## DB별 저장 구조

* **SQLite3**: 국가코드 테이블(`KR`, `US`), 표준 30개 컬럼(명세서·배열 필드는 JSON String), `applicationNumber` PK Upsert.
* **DuckDB**: 국가코드 테이블(`KR`, `US`), 서지·분류·메타 컬럼 + `specification` 단일 JSON 컬럼(총 24컬럼), Upsert.
* **MongoDB**: `PatentDB` 내 국가코드 Collection(`KR`, `US`), `_id = applicationNumber` + `{app, class, meta, specification, image, serialNumber}` Document Upsert.

## 테스트 실행

```bash
pytest -v
```
