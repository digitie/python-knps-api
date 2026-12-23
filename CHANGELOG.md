# 변경 이력

이 문서는 [Keep a Changelog](https://keepachangelog.com/ko/1.1.0/) 형식을 따른다.

## [Unreleased]
- `read_geo_records`가 CSV를 한 행씩 읽어 바로 구간으로 묶는다. 탐방로 파일(910,110행)의 최대 메모리가 약 5.8GB에서 0.6GB로 줄었다. 결과와 오류는 그대로다.
- Python 기준을 3.12로 올렸다(`requires-python >=3.12`). 쓰는 앱이 모두 3.12다. CI도 3.12 하나로 돌린다. 공개 API와 해석 결과는 그대로다.
- 지질명소의 WKT 우회와 범위 밖 좌표를 차단한다.
### 국가지질공원 지질명소 (2026-12-20)

- [geosites CSV 조회](docs/map-1691.md)와 잘못된 위도 처리를 추가했다.

### `http_transport=` 주입 (2026-12-12)

- `KnpsClient(http_transport=...)`가 `httpx.AsyncBaseTransport | None = None`을 받는다. 주면 client가 만드는
  세션의 모든 요청(redirect 후속 포함)이 그 transport로 나간다(호출 로그 래퍼 등) — User-Agent·timeout·redirect
  정책은 라이브러리 것을 그대로 쓴다. transport는 **빌린 것**이라 `aclose()`가 닫지 않는다(호출자 소유). 연결
  한도 같은 transport 옵션은 호출자 몫이다. `session=`과 함께 주면 `ValueError`. 생략하면 종전과 같다.

### 탐방로 구간 id를 자연키로·끊긴 vertex 조각 (2026-12-04)

- 원천 `knps_trails`(2017 CSV)의 `국립공원관리번호`가 4자리 공원사무소(1001~2101) 행에서 유효숫자 두
  자리로 뭉개져 있다(`10015010001` → `10000000000`). 13개 사무소 1,277구간이 12개 값으로 겹쳐, 같은
  id의 vertex를 모두 잇던 조립이 공원 규모를 지그재그로 훑는 단일 선(44~4,481 km, 원천 거리 0.4~19 km)을 만들었다.
- **모든 탐방로 구간의 `source_id`를 구간 자연키 `seg:<공원사무소코드>:<분류코드>:<일련번호>`로 바꿨다**(정수
  부분은 정규화 — `"0001"`·`"1.0"` → `1`). 정상 관리번호 613개도 자연키와 1:1이라 잃는 정보는 없고, 원천이
  뭉개짐을 고치거나 오타 행이 끼거나 부분 읽기(`max_features`)여도 id가 흔들리지 않는다. 관리번호 원값은
  `raw`에 그대로 있고 `raw["__knps_source_id_rule__"]="segment_key"`를 남긴다. 자연키가 빈 vertex는 버리고
  `knps` logger에 개수를 남긴다(실측 0).
- 대표점(`longitude`/`latitude`)은 조립된 선의 첫 점이다.
- 한 구간의 vertex가 파일에서 여러 조각으로 끊겨 오면(실측 119구간, 최대 3조각) 끝점 간격이 가장 작은
  순서·방향으로 잇는다(4조각 이하 전수 비교, 넘으면 가까운 끝점 탐욕). 파일 순서가 이미 이어지면 그대로다.
  이음 간격이 500 m를 넘으면 `knps` logger에 경고한다.
- 구간 자연키 세 열을 형식 변경 감지 표에 넣었다 — 사라지면 `KnpsSchemaDriftError`.
- 실제 파일: 625 → 1,890 record, 공원 규모 지그재그(원천 거리 3배·+500 m 초과) 12 → 0.
- **알려진 한계:** 18구간은 여전히 원천 거리의 1.5~2배다. 조각끼리 끝점이 실제로 떨어져 있어(16구간이
  500 m 넘게 이어짐, 예: `seg:1601:501:30` 33.4 km vs 원천 18.6 km, `seg:1601:501:1`, `seg:1801:501:2`,
  `seg:501:501:19`) 어느 순서로도 한 선이 그 거리가 되지 않는다. 조각을 `MultiLineString`으로 남기는 것은 후속
  선택지다.
- **하류 영향:** 탐방로 `source_id`가 전부 한 번 바뀐다(613 + 1,277). 옛 관리번호 id record는 사라진다.

### 형식 변경 감지 (2026-12-02)

- 원천 파일의 header 이름이 바뀌어 선언 필드의 별칭이 파일 전체에서 하나도 없으면
  `KnpsSchemaDriftError`(`KnpsParseError` 하위, `failure_kind="schema_drift"`)를 낸다. 종전엔
  오류 없이 그 필드가 모든 행에서 None이었다(탐방로는 코스 id 열이 사라지면 0건이 성공으로 나갔다).
  값이 빈 행·일부 행의 키 부재는 정상이다. 예외에는 사라진 필드·별칭·낯선 header만 싣고 값은 싣지 않는다.
- 선언 dataset의 파일이 데이터 행 0개면 `KnpsParseError(failure_kind="empty")`.
- `KnpsClient(schema_drift="warn")`으로 경고만 남기게 낮출 수 있다(기본 `"raise"`).
- **하류 영향:** 원천 형식이 바뀌면 `read_place_records`·`read_geo_records`가 예외를 낸다.
  상세는 docs/knps-api.md "형식 변경 감지".
- SHP `.prj`가 있는데 해석하지 못하면 `KnpsParseError(failure_kind="crs")`를 낸다. 종전엔 좌표계
  모름으로 보고 투영 좌표(미터)를 그대로 내보냈다. `source_crs`로 넘어설 수 있다. `.prj`가 아예 없는
  경우는 종전대로 원본 좌표를 둔다. `pyproj`가 없으면 `failure_kind="dependency"`. 투영 없는 WGS84
  `.prj`는 `pyproj` 없이 읽고, BOM 붙은 `.prj`(`utf-8-sig`)도 읽는다.
- 표 값을 `SourceField(codes, names, verified, source)`로 바꾸고(현재 전부 실측 `verified=True`),
  예외에 `unverified_fields`를 더했다. 모든 drift를 `knps` logger에 남긴다. header 없는 CSV의 첫 행 값은
  메시지에 싣지 않는다. 탐방로 vertex 행이 있는데 코스 0건이면 `failure_kind="empty"`.

### 공원경계·한국보호지역 SHP (2026-11-27)

- `knps_park_boundaries`(15017313)가 공원경계가 아니라 **3 km 버퍼**임을 카탈로그 설명에 적었다
  (원본 메타데이터 `Buffer "3 Kilometers"`, 북한산 240.7 km² vs 공식 76.9). 실제 경계는
  `knps_protected_areas`의 `National Park` 행이다.
- SHP DBF 인코딩을 `.cpg` 선언에서 읽는다(없으면 종전대로 cp949). 한국보호지역 SHP는 UTF-8이라
  `ORIG_NAME` 한글 1,516건이 전부 mojibake였다(`replace`로 일부 byte 소실).
- 한국보호지역 record: `source_id` = `WDPA_PID`(없으면 `WDPAID`, 정수 꼴 `.0` 제거) — 종전엔 행 전체
  hash(`row:…`)라 원천 파일이 바뀌면 같은 보호지역의 id가 바뀌었다. `name` = `ORIG_NAME`,
  `name_en` = `NAME`(`ORIG_NAME`이 비면 `NAME`이 name). 공원경계 record는 `NPK_CD`·`NPK_NM`을
  source_id·name으로 쓴다. 두 규칙은 해당 dataset key에서만 적용한다 — 공원코드는 공원 안 시설마다
  같아 공용 후보에 섞으면 다른 dataset 행이 한 id로 합쳐진다.
  **하류 영향:** 두 dataset의 `source_id`가 바뀐다(행 hash → 전역 id).

### 대피소 SHP

- 대피소의 중첩 ZIP에서 실제 Point 레이어만 typed place record로 읽는다.
  PRJ/명시적 CRS, 엄격한 인코딩, archive 한계, 로컬 멤버별 ID와 geometry raw provenance를 적용한다.
  전역 ID_CD/STN_ID는 보존하고 archive 전체의 중복 전역 ID는 거부한다.
  외부 Reader 전에 SHP/DBF 물리 구조와 누적 record 수를 검증하고 SHX는 무시한다.
  SHP 이외 place 경로에서는 명시적 source_crs를 무시하지 않고 오류로 거부한다.
- 다른 dataset의 CSV/geometry 계약은 유지한다.
  상세 계약과 한계는 docs/knps-api.md의 대피소 절을 참고한다.
- 공식 원본 확인(#17): `knps_shelters` 카탈로그를 포털 현재 배포본
  `FILE_000000003681543`(_20230928, 평면 SHP 22 Point, UTF-8, EPSG:5186)으로 바꾸고
  `formats=("SHP",)`, `verified`로 올렸다. 이전 URL은 2013년 8건짜리 파일이었다.
- 현재 배포본의 DBF 필드명은 10 bytes에서 잘린 UTF-8 한글이다. 필드명 끝의 불완전 시퀀스만
  제거하고(값과 이름 중간 byte는 계속 strict), 대피소 전용 필드 `시설물명`·`순번`을 name·로컬 ID로,
  도로명/지번이 섞인 `위치.주소`를 형태에 따라 road_address/jibun_address로 매핑한다.
- archive의 모든 Point가 이름을 얻지 못하면 DBF 필드 목록과 함께 `KnpsParseError`를 낸다.
- 이름 정규화(#17 후속): 한글 이름 맨 앞의 `現`/`舊` 표식(`(現)`·`（舊）` 포함)을 걷는다
  (공식 대피소 `現노고단대피소` → `노고단대피소`). 괄호 없는 표식은 뒤에 한글·공백이 올 때만 걷는다
  (`現代…` 같은 한자어는 그대로). 걷고 나서 비면 원문을 유지하고, 원문은 `raw`에
  그대로 남는다. 영문 이름(`name_en`)은 건드리지 않는다.


### TPS 제어 변경

- 공통 `AsyncTokenBucket`으로 FIFO·취소·유한한 수치 검증·1 TPS 미만 설정을 지원한다.
- 기존 고정 요청 간격 제한을 토큰 버킷으로 교체했다. 일반 응답과 스트리밍 모두 재시도마다 토큰을 소비한다.
- 사용법과 범위: `docs/async-tps.md`.

### 수정

- 2인 적대적 리뷰어 서브에이전트(동시성/자원관리 관점, 보안/데이터 무결성 관점)의 asyncio 전환
  재검증에서 발견·검증된 버그 2건 수정:
  - `download_artifact()`/`download_geometries()`/`read_place_records()`/`read_geo_records()`가
    CPU-bound CSV/ZIP 파싱과 Pydantic 정규화(`read_file_artifact()`/`extract_geometries()`와
    그 후처리)를 `asyncio.to_thread` 없이 코루틴 안에서 직접 실행해 이벤트 루프를 막던 문제.
    `knps_trails`(실측 910,110 vertex 행)처럼 큰 데이터셋에서는 초 단위로 이벤트 루프 전체가
    멈출 수 있었다. `download_to_rustfs()`의 `boto3.client()` 생성도 함께 스레드로 옮겼다
    (같은 함수의 `path.write_bytes`/`s3_client.put_object`는 이미 올바르게 스레드로 감싸져
    있었음).
  - `download_artifact()`/`download_geometries()`가 `max_bytes`로 다운로드를 잘라 놓고도
    결과 `FileArtifact`/`GeoFeatureCollection`에 아무 신호도 남기지 않아, 호출자가 완전한
    파일을 읽은 것처럼 착각할 수 있던 문제. 두 모델에 `truncated: bool` 필드를 추가하고
    실제 다운로드가 `max_bytes`에 도달했는지 감지해 채워 넣는다.
  - 두 리뷰어 모두 다른 관점에서는 실제 버그를 찾지 못함 — 레이트리미터(`AsyncRateLimiter`)는
    `await asyncio.sleep`을 포함해 critical section 전체를 lock으로 감싸 안전함을 확인, HTTP
    에러 매핑/재시도는 모든 경로에서 타입화된 예외로 귀결됨을 확인, 자격증명(RustFS
    access/secret key)은 `repr=False`로 보호되고 예외 메시지에도 노출되지 않음을 확인,
    다운로드 URL은 항상 고정 카탈로그로만 해석되어 조작 불가능함을 확인.

### 변경

- 14개 저장소 문서 컨벤션 통일 작업의 일환으로 `README.md`/`AGENTS.md`/`CLAUDE.md`/`docs/decisions.md` 구조를 정리하고, `LICENSE`(GPL-3.0-or-later)와 이 `CHANGELOG.md`를 추가했다.
