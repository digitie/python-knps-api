# KNPS file dataset scope

이 문서는 `python-knps-api`가 제공할 국립공원공단(KNPS) 공개 데이터 catalog와 public client 방향성을 기록한다.

## Client API shape

- public client는 `httpx`/`asyncio` 기반이다.
- 생성 방식은 `KnpsClient()`, `KnpsClient.from_env()`, `async with`를 지원한다.
- data.go.kr 파일 다운로드는 2026-05-25 live check 기준으로 별도 키 없이 동작한다.
- `rate limit`, `exception`은 KNPS 전용 계층이다. 다른 provider의 예외를 import하지 않는다.
- downstream인 `python-krtour-map`은 wrapper/adapter를 만들지 않고 이 라이브러리의 public client/catalog/model을 직접 사용한다.

## 구현 상태

| 영역 | 상태 | 비고 |
|------|------|------|
| catalog model | implemented | `FileDataset`, `CatalogEntry` |
| file dataset catalog | implemented | 13개 직접 다운로드 URL 검증, `knps_basic_statistics`는 URL 미확인 |
| file artifact DTO | implemented | `FileArtifact`, `FileMember`, `CsvPreview` |
| SHP/CSV geometry parser | implemented | `geo` extra의 `pyshp`/`pyproj`로 `GeoFeatureCollection` 추출, `.prj`/명시 `source_crs`로 WGS84 재투영 |
| typed feature model | planned | 원본 provider model만 제공, feature 변환은 krtour-map ETL |

## OpenAPI

KNPS는 현재 이 라이브러리에서 OpenAPI catalog를 제공하지 않는다. data.go.kr의 KNPS 공개 catalog는 파일데이터 중심이며, `apis.data.go.kr/B551011/...` prefix는 한국관광공사(KTO) 서비스 코드라 KNPS endpoint로 사용하지 않는다. 추정 URL은 catalog와 debug UI에 올리지 않는다.

## File datasets

`python-krtour-map/docs/forest-feature-etl.md`의 KNPS §11을 seed catalog로 삼는다. data.go.kr 상세 ID는 live test에서 확정하며, 확정 전에는 `verification_status="needs_verification"`을 유지한다.

| key | 공식 이름 | data.go.kr | format | geometry | feature |
|-----|-----------|------------|--------|----------|---------|
| `knps_park_boundaries` | 국립공원공단_국립공원 공원경계_20231231 | `15017313` | SHP | MultiPolygon | area — **공원경계 3 km 버퍼**(아래 주의) |
| `knps_trails` | 국립공원공단_국립공원 탐방로 공간데이터_20170928 | `15003467` | CSV | LineString | route |
| `knps_visitor_centers` | 국립공원공단_국립공원 탐방안내소 공간데이터_20141219 | `15003445` | CSV | Point | place |
| `knps_hazard_zones` | 국립공원공단_국립공원 위험지역 공간데이터_20180816 | `15003441` | CSV | Polygon | area |
| `knps_weather_stations` | 국립공원공단_통합방재시스템_기상관측장비_20210928 | `15090557` | CSV | Point | weather |
| `geosites` | 국립공원공단_국가지질공원 지질명소_20240923 | `15137890` | CSV | Point | place |
| `knps_restrooms` | 국립공원공단_국립공원 화장실 공간데이터_20141219 | `15003468` | CSV | Point | place |
| `knps_cultural_resources` | 국립공원공단_국립공원 문화자원 공간데이터_20141219 | `15003443` | CSV | Point | place |
| `knps_campgrounds` | 국립공원공단_국립공원 야영장 공간데이터_20141219 | `15003469` | CSV | Point | place |
| `knps_shelters` | 국립공원공단_국립공원 대피소_20230928 | `2982556` | SHP | Point | place |
| `knps_park_offices` | 국립공원 공원사무소 공간데이터_20180813 | `15003440` | CSV | Point | place |
| `knps_linear_facilities` | 국립공원공단_국립공원 선형시설_20181231 | `15091972` | CSV | LineString | route |
| `knps_basic_statistics` | 국립공원공단_국립공원기본통계2020 | `15087598` | CSV | n/a | timeseries |
| `knps_visitor_statistics` | 국립공원공단_국립공원 탐방객 통계 | `15107577` | CSV/XLSX | n/a | timeseries |
| `knps_protected_areas` | 국립공원공단_한국보호지역 데이터_20161231 | `15127921` | CSV+SHP | Polygon | area — 국립공원 22곳의 실제 경계 포함 |
| `knps_lod_table_catalog` | 국립공원공단_LOD 공간데이터 테이블 목록 | `15118945` | CSV | n/a | metadata |

## 공간데이터 처리 원칙

- 원본 좌표계는 EPSG:5179 또는 5186일 수 있다. parser는 `source_crs`(또는 shapefile `.prj`)가 확인되면 WGS84로 재투영하고, `GeoFeatureCollection.source_crs`/`crs`에 원본·현재 좌표계를 함께 보존한다. `.prj`도 `source_crs`도 없으면 원본 좌표를 그대로 둔다. `.prj`가 있는데 해석하지 못하면(깨진 WKT·빈 파일) 원본 좌표를 경위도로 내보내지 않고 `KnpsParseError(failure_kind="crs")`를 낸다. 해석에 `pyproj`가 필요한데 없으면 `failure_kind="dependency"`다. 투영 없는 WGS84 지리좌표 `.prj`(`GEOGCS["GCS_WGS_1984"…]`)는 `pyproj` 없이 `EPSG:4326`으로 읽고, BOM 붙은 `.prj`(`utf-8-sig`)도 읽는다 — 틀린 좌표가 실패한 수집보다 나쁘다. 원천 좌표계를 아는 호출자는 `source_crs`로 넘어선다.
- SHP 한글 인코딩은 `.cpg`(DBF code page 선언)가 있으면 그것을 따르고(`UTF-8`·`65001`·`ANSI 949`…),
  없거나 모르는 값이면 CP949로 읽는다. 한국보호지역 SHP는 `.cpg`로 UTF-8을 선언한다.
- **`knps_park_boundaries`는 공원 경계가 아니다.** 원본 `BSI_NPK_BBNDR.shp.xml` 처리 이력에
  `Buffer … "3 Kilometers" FULL ROUND`가 있다 — 공원경계를 3 km 넓힌 면이다(2026-11-27 실측:
  북한산 240.7 km² vs 공식 76.9, 지리산 977.6 vs 483.0, 경주 659.4 vs 136.6). 실제 경계가 필요하면
  `knps_protected_areas`의 `DESIG_ENG='National Park'` 22행을 쓴다(2023-12-31 승격한 팔공산은
  2016 기준이라 `Provincial Park` 행, 124.9 km² vs 공식 125.2).
- 한국보호지역(WDPA 형식) record의 `source_id`는 `WDPA_PID`(없으면 `WDPAID`, DBF 숫자의 `.0` 제거),
  `name`은 `ORIG_NAME`, `name_en`은 `NAME`이다. 공원경계 SHP는 `NPK_CD`·`NPK_NM`을 쓴다.
- ZIP 내부에 CSV와 shapefile이 함께 있으면 record 식별자는 shapefile attribute를 우선하고, CSV는 부가 필드 보강에 사용한다.
- geometry 추출은 `client.files.extract_geometries(key, data, ...)` 또는 `await client.files.download_geometries(key, ...)`로 호출한다. CSV는 WKT 컬럼 또는 위경도 컬럼을 자동 감지한다.
- geometry가 없는 통계/media dataset은 feature 본문에 섞지 않고 별도 timeseries/source link로 전달한다.

## 형식 변경 감지 (2026-12-02)

정규화는 header가 없으면 그 필드를 None(id는 행 hash)으로 둔다. 원천이 header 이름을 바꾸면
오류 없이 모든 행이 비게 되므로(python-krex-api#22 휴게소 사고와 같은 부류), dataset마다
"원천이 보내는 필드"를 `knps.records.PLACE_RECORD_SCHEMAS`·`GEO_RECORD_SCHEMAS`와
`knps.place_shp.SHELTER_RECORD_SCHEMA`에 별칭 목록으로 선언한다. 파일(SHP는 Point 레이어) 하나의
header 집합에 어떤 선언 필드의 별칭이 **하나도 없으면** `KnpsSchemaDriftError`
(`KnpsParseError` 하위, `failure_kind="schema_drift"`)를 낸다. 예외에는 dataset key, 사라진 필드와
그 별칭(`missing_fields`), 별칭에 안 맞는 header 최대 10개(`unmapped_keys`)만 싣고 값은 싣지 않는다.

- 값이 빈 행은 정상이다(키 부재와 구분). 일부 행에만 key가 없는 것도 정상이다.
- 선언 표는 2026-12-02 live 파일의 실제 header로 맞췄다(`tests/data/knps_live_headers_2026-12-02.json`,
  header 이름만). 원천에 처음부터 없는 열(화장실·문화자원의 전화번호, 기상관측장비의 영문명·도로명)은
  선언하지 않는다. 표에 없는 dataset(통계·LOD 목록)은 검사하지 않는다.
- 선언 dataset의 파일에 데이터 행이 0개면 `KnpsParseError(failure_kind="empty")`다 — 빈 tuple을
  성공으로 돌려주면 소비자의 snapshot 적재가 그 source를 통째로 은퇴시킬 수 있다.
- 새 header가 생긴 것만으로는 실패하지 않는다.
- 표의 각 필드는 `SourceField(codes, names, verified, source)`다(krforest·khoa 등과 같은 API). 지금 표의
  필드는 모두 2026-12-02 실측이라 `verified=True`다. `verified=False` 필드만 사라지면 경고만 내고, 검증
  필드와 함께 사라지면 예외 메시지에 `[미검증]`, 속성 `unverified_fields`로 싣는다. 승격은 실제 파일의
  header 이름을 `tests/data`에 남기고 표에서 `live(...)`로 바꾸는 것이다.
- 모든 drift(경고·예외)는 `knps` logger에 header 이름만으로 남는다. header 행이 값처럼 보이면(숫자·날짜·
  WKT·60자 초과 — header 없는 CSV) 첫 데이터 행의 값이므로 이름을 싣지 않고 열 수만 적는다.
- 탐방로(`knps_trails`)는 vertex 행이 있는데 코스가 하나도 묶이지 않으면(코스 id 열은 있으나 값이 전부
  빔) `KnpsParseError(failure_kind="empty")`다.
- 탐방로 vertex는 구간 자연키(`공원사무소코드`·`분류코드`·`일련번호`, 실측 1,890구간에서 유일)로 묶고
  `source_id="seg:<사무소>:<분류>:<일련>"`(정수 부분 정규화)을 준다. `국립공원관리번호`는 4자리 공원사무소
  (1001~2101) 행에서 유효숫자 두 자리로 뭉개져 여러 구간이 한 값을 쓰므로(2026-12-04 실측 12개 값·1,277구간)
  id로 쓰지 않고 `raw`에만 남긴다(`raw["__knps_source_id_rule__"]="segment_key"`). 자연키가 빈 vertex는 버린다.
  대표점은 조립된 선의 첫 점이다. 한 구간의 vertex가 끊겨 오면 끝점 간격이 가장 작은 순서·방향으로 잇고(파일
  순서가 이어지면 그대로), 500 m 넘게 이으면 경고한다. 조각 사이가 실제로 떨어진 18구간은 원천 거리의 1.5~2배로
  남는다(알려진 한계, `MultiLineString`은 후속 선택지). 자연키 세 열은 형식 변경 감지 대상이다.
- 끄는 손잡이: `KnpsClient(schema_drift="warn")`은 `knps` logger 경고만 남기고 종전처럼 계속한다.
  기본은 `"raise"`.
- 알려진 공백: `knps_linear_facilities` geo record는 어느 선언 필드에도 맞지 않는다(SHP `시설명`·`라벨`·
  bare `ID_CD` — geo 경로는 bare 영문 코드를 읽지 않아 source_id가 행 hash). 선언 표가 비어 있다.

## 제외/보류

- 생태 연구용 식생도, 멸종위기종 서식지는 v1 feature provider 범위 밖이다. 보안/마스킹 정책이 먼저 필요하다.
- 예약 결제, 실시간 예약 가능 여부는 KNPS 예약 시스템 정책과 robots/login 흐름 확인 전까지 제외한다.

## 대피소 중첩 SHP (2026-11-07)

issue #17의 대피소 읽기는 CSV뿐 아니라 ZIP 안의 중첩 ZIP/SHP도 지원한다.
아래 목록은 합성 fixture로 고정한 파서 계약이다. 실제 공식 원본 확인 결과는
"공식 원천 확인 (2026-11-09)" 절에 있다. 운영 적재 성공을 뜻하지 않는다.

    records = await client.files.read_place_records("knps_shelters")
    # PRJ가 없을 때만 공식 근거로 확인한 CRS를 호출자가 명시한다.
    # records = await client.files.read_place_records(
    #     "knps_shelters", source_crs=officially_verified_source_crs
    # )

- Point/PointZ/PointM의 XY만 WGS84 경위도로 제공한다. 부지 Polygon, MultiPoint,
  선형 레이어를 중심점으로 대체하지 않는다. Point가 없는 SHP archive는 오류다.
- 유효한 PRJ 또는 명시적 source_crs가 필수다. 없거나 잘못되면 거부한다.
  원본 숫자가 경위도처럼 보인다는 이유로 CRS를 추정하지 않는다. 명시적 CRS는 PRJ보다 우선한다.
- CPG가 있으면 해당 인코딩을 엄격히 적용한다. CPG가 없으면 기존 SHP 경로와 같은
  CP949를 사용하되 대체 문자로 복구하지 않는다. 실제 원천 인코딩 확인은 필요하다.
- DBF 영문 bare code는 대피소 경로에서만 bare_codes=True로 기존 normalizer에 연결한다.
  기존에 의미가 정의된 KOR_NM/ID_CD/OBJECTID 등의 후보만 정규화하고 새 필드는 추측하지 않는다.
  알 수 없는 속성은 raw에 남고 정규화 name은 None일 수 있다.
- 기존 normalizer가 선택한 전역 ID_CD/STN_ID는 source_id로 그대로 보존한다.
  중첩 archive나 SHP 파일명이 바뀌어도 이 ID는 바뀌지 않는다.
  전체 archive의 중복 전역 ID는 내용이 같더라도 오류다. 가짜 ID를 만들거나 덮어쓰지 않는다.
- 로컬 OBJECTID/SEQNO/NO 및 식별자 없는 행만 멤버 경로와 원래 식별자의 SHA256으로
  범위를 한정한다. 출처 경로는 source_member에 남긴다. 다른 멤버의 같은 로컬 ID/0 값은
  합쳐지지 않는다. 같은 멤버의 중복 ID는 오류다. 식별자 없는 행은 속성 해시와 실제 좌표를
  사용한다. 파일명 변경은 로컬 ID만 바꾸며, 실제 원천 ID의 품질을 검증했다고 주장하지 않는다.
- 원래 DBF key/value는 raw에 그대로 두고 예약 key 세 개를 추가한다:
  __knps_point_wgs84__ (XY JSON), __knps_source_member__, __knps_source_crs__.
  소비자가 raw만 해시해도 geometry-only 변경을 감지한다. 실제 ID가 있으면 좌표만
  이동해도 source_id는 유지된다. 예약 key 충돌은 오류다.
- pyshp Reader 생성 전에 SHP header의 실제 길이, 각 record의 양수 길이·전진·경계,
  Point body 크기와 물리 개수를 독립적으로 검증한다. DBF의 header/descriptor,
  양수 stride와 필드 폭의 합, count와 실제 bytes, 삭제 flag도 먼저 검증한다.
  SHP 물리 개수와 DBF count가 다르면 부분 성공하지 않는다.
- SHX는 있더라도 읽지 않는다. 검증된 SHP 본문을 순차 읽으므로 오래된 SHX가
  실제 Point를 숨기지 못한다. 사전 검증에서 NULL shape는 정확히 type 4 bytes만 허용한다.
  DBF 삭제 행의 NULL은 같은 행 번호와 함께 제외하고, 활성 DBF 행의 NULL은 계속 오류다.
- 중첩 ZIP 깊이 최대 3(바깥 ZIP은 0), 총 멤버 10,000, 멤버당 256 MiB,
  누적 해제 크기 512 MiB와 archive 전체 물리 SHP record 100,000개가 상한이다.
  record 상한은 각 레이어를 Reader/typed record로 만들기 전에 검사한다.
  중첩 ZIP 자체와 내부 멤버를 모두 누적 계산한다.
  경로 순회·모호한 대소문자 중복 경로는 거부하고 파일을 디스크에 추출하지 않는다.
- read_place_records의 명시적 source_crs는 대피소 SHP에만 적용한다. SHP 경로가
  아닌 plain CSV/CSV ZIP 및 다른 CSV dataset은 CSV reader/normalizer 진입 전에
  KnpsParseError로 거부한다. None 기본값의 기존 CSV 동작은 유지한다.
- 다른 dataset의 geometry 선택, CSV 전체 행 읽기, 비동기 thread offload는 그대로다.
  SHP-only bytes를 CSV 전용 read_all_csv_rows에 전달하면 계속 오류다.

### 공식 원천 확인 (2026-11-09)

data.go.kr 2982556의 현재 배포본과 이전 카탈로그 URL을 직접 받아 확인했다. 두 파일 원본은
`tests/fixtures/shelters/`에 그대로 두었고(작아서 자르지 않음, 이용허락범위 제한 없음)
`tests/test_shelters_official.py`가 회귀를 고정한다. 카탈로그는 현재 배포본으로 바꾸고 verified로 올렸다.

| 항목 | 현재 배포본 | 이전 URL(2013) |
| --- | --- | --- |
| 포털 파일명 / 갱신 | 국립공원공단_국립공원 대피소_20230928 / 2026-07-25 (publicDataHistSn 7) | _20131102 |
| atchFileId | `FILE_000000003681543` | `FILE_000000000377005` |
| bytes / SHA256 | 4,820 / `3c73d523d53e0892…62c1100cde4193ef73a24bcb980a8cdfc9` | 18,845 / `7be2d9075c881864…6519e862298b0ac` |
| 구조 | 평면 ZIP: `국립공원_대피소.{shp,shx,dbf,prj,cpg,qmd}` | 중첩 ZIP: PT2~PT6 + PG.ZIP(안에 PG2~6 ZIP) |
| Point 수 | 22 (지리산 8·설악산 5·덕유산 2·오대산 1·북한산 5·소백산 1) | 8 (한라산 7·오대산 1; PT3/5/6은 0건) |
| CPG / PRJ | UTF-8 / KGD2002 Central Belt 2010 (EPSG:5186) | 없음(CP949) / ITRF2000 TM CM127 FE200000 FN600000 (5186과 같은 투영) |
| ID | `순번`(421~442, 파일 로컬) — 전역 ID 없음 | `ID_CD`(전역) |

- 현재 배포본 DBF 필드: `fid`, `순번`, `사무소`, `시설물명`→`시설물`, `위치.주소`→`위치.주`,
  `경도`, `위도`, `연면적.`, `시설물_`(값 "대피소"), `시공년도`→`시공년`. dBASE 필드명 10 bytes
  한계로 UTF-8 한글 이름이 문자 중간에서 잘려 있다(`시설물\xeb`). 값은 정상 UTF-8이다.
  대피소 경로는 필드명 **끝의 불완전 다중 바이트 시퀀스만** 떼어낸다. 이름 중간의 잘못된 byte와
  모든 값은 계속 strict로 디코딩해 거부한다. raw key는 잘린 접두부(`시설물` 등)로 보존한다.
- 대피소 전용 필드 매핑(일반 CSV normalizer에는 넣지 않는다): name←`시설물명`/`시설물`,
  로컬 ID←`순번`, 주소←`위치.주소`/`위치.주`. 이 한 열에 도로명과 지번이 섞여 있어
  "…로/…길 + 건물번호"면 road_address, 아니면 jibun_address에 넣는다(22건 중 9/13, 원문은 raw).
  `순번`은 전역 ID가 아니므로 멤버 경로와 함께 SHA256(`shp:…`)으로 범위를 한정한다.
  좌표는 identity에 넣지 않는다. 파일명(`국립공원_대피소.shp`)이 바뀌면 source_id가 바뀐다.
- 재투영 결과는 DBF의 `경도`/`위도`와 일치한다(실측 최대 차 1.4e-14°, 테스트 허용 1e-6°). 동봉된 QGIS `.qmd`는
  EPSG:5179라고 적혀 있지만 좌표·PRJ와 맞지 않으므로 사용하지 않는다(PRJ가 정본).
- 스키마가 바뀌어 archive의 모든 Point가 이름을 못 얻으면 `KnpsParseError`
  ("no recognizable shelter name field … DBF fields=[…]")로 실패한다. 이름 없는 N건을 성공으로
  넘기지 않는다. 일부 행만 이름이 없으면 그 행은 name=None으로 남는다.
- 포털은 같은 dataset에 CSV를 별도로 올리지 않았다(확장자 SHP, OpenAPI 없음).
Map은 병합된 provider를 소비하고 동일 ID의 좌표 변경이 raw payload hash에 반영되는지
검증한다. 이 변경은 새 dataset 정책·운영 schedule·적재를 제공하지 않는다.
