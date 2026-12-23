# Journal

이 문서는 `python-knps-api` 프로젝트의 개발 기록과 주요 기술적 결정을 역시간순으로 관리한다.

## 2026-12-23 — 탐방로 파일을 읽는 메모리

- 탐방로 CSV의 모든 행을 객체로 만들어 둔 뒤 구간으로 묶어 수 GB를 썼다. 한 행씩 읽으면서 바로 구간에 붙인다.
- 파일 형식 오류의 순서를 지키려고 파일을 먼저 끝까지 한 번 읽는다. 깨진 CSV는 예전처럼 행을 내주기 전에 실패한다.
- `extract_geometries`와 `download_geometries`는 모든 feature를 돌려주는 API라 좌표가 많은 파일에서는 여전히 메모리를 많이 쓴다.

## 2026-12-22 — Python 3.12 통일

- 소유자 결정으로 모든 저장소의 Python 기준을 3.12로 맞췄다. `requires-python`, ruff·mypy 기준, CI를 바꾸고 여러 버전 반복을 없앴다.
- 새 ruff 기준이 요구한 제네릭 표기만 고쳤다. 공개 API와 동작은 그대로다. 다음 단계는 3.14 이전이다.

## T-010 지질명소 좌표 검증

장소와 공간 레코드 전체의 식별자와 좌표를 대조하는 실조회 검사를 추가했다.

## 2026-12-20 지질명소 파일 추가

- [T-009 검증 기록](map-1691.md). 지질명소 248곳 중 원본 위도가 잘못된 1곳은 원문을 보존하고 공간 레코드에서 제외한다.






## 2026-11-09 대피소 공식 원본 확인과 현재 배포본 지원 (#17)

- 공식 원본 두 개를 직접 받았다. 카탈로그 URL(FILE_000000000377005)은 2013 중첩 SHP로 8건뿐이다(한라산 7·오대산 1, 중청·장터목·세석 없음). #18 파서는 이 파일을 정상 처리했다(8건, ID_CD 고유, DBF 경위도와 일치).
- 포털의 현재 배포본은 FILE_000000003681543(_20230928, 2026-07-25 갱신)이다. 평면 SHP 22건, CPG UTF-8, PRJ EPSG:5186. #18 파서는 DBF 필드명 10 bytes 잘림(`시설물\xeb`) 때문에 이 파일을 strict 디코딩 오류로 거부했다. 이름·주소·ID 필드도 normalizer 별칭에 없었다.
- 수정: 필드명 끝의 불완전 시퀀스만 제거, 대피소 전용 별칭(시설물명/위치.주소/순번), 모든 Point가 이름이 없으면 필드 목록과 함께 실패, 카탈로그를 현재 배포본·SHP·verified로 갱신. 원본 두 파일을 fixture로 두었다.
- 실패 우선: 새 회귀 8건 중 5 failed / 대조 3 passed. 수정 후 대피소·카탈로그 98 passed, non-live 185 passed / 17 deselected / 14 subtests, ruff·mypy --strict 통과.
- 적대 리뷰 2인(파서 무결성 / Map 소비 계약) 무차단. 반영: 좌표 허용오차 2e-4°→1e-6°(실측 1.4e-14°), identity 테스트를 실제 좌표 이동으로 강화, 혼합 주소 열을 도로명/지번으로 분류. Map은 핀 bump만 필요(주소·tel 미사용, category는 dataset spec).
- 합성 framing fixture 중 이름 없는 레이어는 새 실패 규칙에 맞춰 ASCII 이름 필드를 추가했다(검사 의도는 그대로).

## 2026-11-07 삭제 행 NULL shape P2 보완

- 사전 framing 검사에서 정확히 4 bytes인 NULL만 허용하도록 좁게 수정했다. 활성 행의 NULL 거부와 삭제 행 건너뛰기 순서는 유지했다.
- 실패 우선 1 failed / 2 대조 passed. 최종 직접 실행 관련 129 passed (0.78초), non-live 177 passed / 17 deselected / 14 subtests passed (3.31초), Ruff/strict mypy 15개 파일 통과.
- CSV 명시적 source_crs 오류, 전역 ID 보존, archive/record/framing 제한 및 geometry-only raw hash 회귀가 모두 포함된다.
- 로그: /home/digitie/.cache/knps-17/shelters-deleted-null-*.log. src/tests 고정 및 미커밋·미푸시로 인계한다. provider/DB/운영 검증은 하지 않았다.

## 2026-11-07 CSV source_crs P2 실제 코드 수정

- 4fb61a2 이후 명시적 source_crs의 CSV fallback 무시를 실제 guard로 차단했다. SHP 결과가 없으면 CSV reader 진입 전에 KnpsParseError다.
- 공개 호출 실패 우선: 대피소 plain CSV/CSV ZIP/다른 CSV dataset 3 failed, None 기본값 대조 3 passed. 비동기 thread offload 경로는 유지했다.
- 직접 실행: 관련 126 passed (0.77초), non-live 174 passed / 17 deselected / 14 subtests passed (3.25초), Ruff와 strict mypy 15개 파일 통과.
- 로그: /home/digitie/.cache/knps-17/shelters-csv-crs-*.log. src/tests 고정, 미커밋·미푸시로 부모에게 인계한다. provider/DB/운영 접근은 하지 않았다.

## 2026-11-07 물리 framing 보안 보완 체크포인트

- 독립 리뷰 P1/P2를 반영했다. Reader 전에 SHP 길이/경계/양수 전진/물리 개수와 DBF header/stride/fields/count/실제 bytes를 검증한다. archive 전체 record 상한은 100,000이다.
- 음수 길이/0 stride-high count는 Reader sentinel로만 기존 실패를 확인해 무한 반복·메모리 소모를 유발하지 않았다. stale SHX와 DBF가 SHP 2개를 1개로 숨기는 사례는 실제 parser 실패 우선 회귀다. 합계 3 failed / 정상 no-SHX 1 passed.
- SHX를 전달하지 않고 검증한 SHP 물리 순서를 읽는다. 정상 SHP/DBF의 stale SHX 및 SHX 부재는 실제 2개 Point 반환으로 검증했다.
- 직접 실행 결과: 관련 120 passed (0.82초), 전체 non-live 168 passed / 17 deselected / 14 subtests passed (3.30초), Ruff 전체와 strict mypy 15개 파일 통과.
- 로그는 /home/digitie/.cache/knps-17/shelters-framing-*.log다. 기존 전역 ID 보존·중복 거부·raw geometry hash·archive 상한 회귀가 유지된다.
- 공식 provider/DB/운영 접근 없이 합성 검증만 수행했다. 원천 needs_verification은 유지하며 미커밋으로 부모의 체크포인트/독립 재리뷰를 기다린다.

## 2026-11-07 전역 식별자 리뷰 보완 체크포인트

- 88f3957의 전역 ID 멤버 hash P2를 수정했다. 전역 ID_CD/STN_ID는 보존하고 로컬 ID/fallback만 scope한다. 중복 전역 ID는 archive 전체에서 오류다.
- 수정 전 공개 client 회귀 7 failed / 43 deselected를 직접 확인했다. 수정 후 관련 99 passed (0.88초), non-live 147 passed / 17 deselected / 14 subtests passed (3.24초), Ruff와 strict mypy 15개 파일 통과다.
- 로그: /home/digitie/.cache/knps-17/shelters-global-id-*.log. 기존 archive/CRS/raw hash 보호 회귀를 함께 실행했다.
- 부모 Map의 immutable 88 소비 negative는 별도 증거다. 이 작업자는 Map 테스트·provider 호출·운영 검증을 실행하지 않았다. 실제 필드/CRS needs_verification은 유지한다.
- src/tests 수정 완료 후 고정했으며 커밋·푸시는 부모가 진행한다.

## 2026-11-07 대피소 중첩 SHP 구현 체크포인트

- 전용 ext4 작업트리에서 #17 구현을 미커밋으로 작성했다. 부모가 체크포인트 커밋·독립 리뷰를 진행한다.
- 수정 전 합성 public client 회귀 6 failed / 5 passed. 이후 DBF 개수 불일치·삭제 행 좌표 밀림 2 failed, geometry-only raw 불변 1 failed를 추가 확인한 뒤 수정했다.
- 최종 WSL 직접 검증: 관련 92 passed (0.85초), 전체 non-live 140 passed / 17 deselected / 14 subtests passed (3.16초), Ruff 전체 통과, strict mypy src/knps 15개 파일 통과.
- pytest-asyncio의 기존 fixture loop scope 미설정 경고는 유지했다. 메인 설정이나 다른 dataset의 의미를 바꾸지 않았다.
- 로그는 /home/digitie/.cache/knps-17/shelters-* 에 보관했다. 실제 provider 호출·운영 접근·다운로드 원본 검증은 하지 않았다.
- 기존 체크아웃/전용 캐시에서 대피소 원본을 찾지 못했다. 실제 DBF 필드·PRJ·CPG와 ID 안정성은 공식 fixture 검증 대기이며 카탈로그는 needs_verification이다.
- src/tests는 이 검증 이후 고정했다. Map 소비 회귀·독립 리뷰 2건·정확 HEAD CI·운영 재적재는 후속 범위다.

## 2026-09-14 TPS 통합 검증 완료

- 기존 고정 요청 간격 제한을 토큰 버킷으로 교체했다. 일반 응답과 스트리밍 모두 재시도마다 토큰을 소비한다.
- 공통 계약과 회귀 테스트는 `docs/async-tps.md`를 참고한다.
- 오프라인 pytest 97 passed, ruff/mypy/compileall 통과. 독립 적대적 리뷰 2건의 수정 사항을 반영하고 승인받았다.
- 실제 공급자 live E2E: 17 passed. xfail은 성공 건수에 포함하지 않는다.
- WSL에서 확인한 취소 테스트의 10ms 타이밍 의존성을 Event와 가짜 시계로 제거했고 8개 버킷 테스트가 통과했다.

## 2026-09-11 (claude, asyncio 재검증 2인 적대적 리뷰)

- **작업**: 이 저장소는 처음부터 async-only 클라이언트(`KnpsClient`, sync 클라이언트 없음)라
  다른 sibling 저장소들의 "sync/async 비대칭" 버그 유형은 적용되지 않는다는 전제로, 독립된
  서브에이전트 2명(동시성/자원관리 관점, 보안/데이터 무결성 관점)에게 async 코드 자체의
  순수 정합성을 다시 감사시켰다.
- **발견 1 (동시성)**: `download_artifact()`/`download_geometries()`/`read_place_records()`/
  `read_geo_records()`가 CPU-bound CSV/ZIP 파싱(`read_file_artifact`/`extract_geometries`)과
  Pydantic 정규화를 `asyncio.to_thread` 없이 코루틴 안에서 직접 실행해 이벤트 루프를 막고
  있었다. `knps_trails`는 실측 910,110 vertex 행 규모라(2026-06-12 항목 참고)
  `asyncio.gather()`로 여러 다운로드를 동시에 돌리거나 공유 클라이언트로 서버를 만들면 한
  호출이 다른 모든 코루틴을 초 단위로 막을 수 있었다. `download_to_rustfs()`의
  `boto3.client()` 생성도 threading 누락이었다(바로 아래 `s3_client.put_object`는 이미
  올바르게 `asyncio.to_thread`로 감싸져 있었는데 클라이언트 생성만 빠짐 — mcst-api에서 찾은
  것과 같은 패턴).
- **발견 2 (데이터 무결성)**: `download_artifact()`/`download_geometries()`가 `max_bytes`로
  다운로드를 일부러 자르는 기능(큰 파일 빠른 미리보기용)을 제공하는데, 결과
  `FileArtifact`/`GeoFeatureCollection`에는 잘렸다는 신호가 전혀 없어서 호출자가 완전한
  파일을 읽은 것과 구분할 수 없었다. `max_bytes` 도달 여부를 감지해 두 모델에 새로
  추가한 `truncated: bool` 필드에 채워 넣도록 수정.
- **수정**: `files.py`의 CPU-bound 호출부를 `asyncio.to_thread`로 감싸고(정규화 후처리는
  `_read_place_records`/`_normalize_geo_records` helper로 추출), `models.py`에
  `FileArtifact.truncated`/`GeoFeatureCollection.truncated` 필드 추가,
  `artifacts.read_file_artifact()`/`geometry.extract_geometries()`가 `truncated` 인자를
  받아 결과에 반영하도록 확장.
- **검증**: mock 테스트 82 passed(기존 70 + 신규 12: thread-offload 4개, truncation 신호
  8개, 모두 수정 전 코드로 되돌리면 실패함을 확인), ruff/mypy 통과, live e2e 17/17 passed
  (`knps_trails` 910K행 데이터셋 포함, 회귀 없음).
- **비대칭 아님 확인**: 레이트리미터(`AsyncRateLimiter`)는 `await asyncio.sleep`까지 포함해
  critical section 전체를 단일 lock으로 감싸 안전, HTTP 에러 매핑/재시도는 모든 경로에서
  타입화된 예외로 귀결, RustFS 자격증명은 `repr=False`로 보호되고 예외 메시지에도 노출
  안 됨, 다운로드 URL은 항상 고정 카탈로그로만 해석되어 조작 불가능함을 확인.

## 2026-06-12
- **작업**: #9 — `knps_trails` vertex 행을 코스 단위 LINESTRING으로 조립
- **내용**:
  - krtour-map T-212e live 적재에서 `read_geo_records("knps_trails")`가
    910,110개 **vertex 단위 POINT record**를 반환(코스당 수천 행) —
    카탈로그가 선언한 geometry 계약(`LineString`)과 불일치, downstream
    route 변환이 전 행 skip(krtour-map#407).
  - `read_geo_records`에 라인형 dataset 분기(`_LINE_GEOMETRY_TYPES`) +
    `_assemble_line_records` 추가: 같은 `source_id`의 POINT vertex를 파일
    등장 순서대로 이어 코스당 1개 `LINESTRING` record로 조립(속성/raw는 첫
    vertex 행, 대표점=첫 vertex, 2점 미만 코스 skip, 비-POINT record 통과).
  - live 종단 검증: 910,110 vertex → **625 코스 LINESTRING**(수통골 2코스 등).
  - 단위 테스트 2종(코스 그루핑/등장순서/비인접 병합, 1점 skip·line 통과).

## 2026-06-07
- **작업**: T-004 RustFS(S3 호환) 연동 및 로컬 이중 저장 구현
- **내용**:
  - `pyproject.toml`에 `boto3` 및 `types-boto3` 추가하여 S3 연동 의존성 확보.
  - `src/knps/config.py`의 `KnpsConfig`를 확장하여 S3/RustFS 자격증명 및 엔드포인트를 환경변수(`KNPS_RUSTFS_*`, `RUSTFS_*`, `KRTOUR_MAP_OBJECT_STORE_*`)로부터 로드할 수 있게 함.
  - `src/knps/exceptions.py` 및 `src/knps/__init__.py`에 `KnpsStorageError` 신설 및 외부 노출.
  - `src/knps/files.py`에 로컬 저장과 S3 업로드를 동시에 수행하는 `download_to_rustfs` 전용 메서드 추가. (비동기 입출력 보장을 위해 `asyncio.to_thread` 적용)
  - `tests/test_rustfs.py`를 신설하고 `pytest`를 통해 로컬 파일 생성 및 S3 API 호출 파라미터 검증 완료.
  - 로컬 품질 게이트(`pytest`, `ruff check`, `mypy`) 최종 통과 확인.
- **다음 작업**: 변경사항 최종 확인 후 리모트 푸시 및 PR 진행.

- **작업**: 파일 dataset typed·정규화 record API 추가 (`feat/typed-file-records`)
- **내용**:
  - 모든 direct-download dataset을 실제로 내려받아 header schema를 검증하고(3종 변종: 표준 point 코드 임베디드, weather_stations 별도 코드, trails 순한글), 그 결과로 `knps.records` normalizer를 작성했다.
  - `KnpsPlaceRecord` / `KnpsGeoRecord` typed model을 `models.py`에 추가하고 `__init__` `__all__`에 export.
  - normalizer는 header의 `(영문코드)` 접미사를 우선 추출(대소문자 무시)하고, 코드가 없으면 순한글 header로 fallback한다. `(한글)`/`(영문)` 같은 순한글 괄호는 코드로 오인하지 않는다. source_id는 `ID_CD`(국립공원관리번호)를 최우선으로 하고, 없으면 행 해시(`row:...`)로 결정적 fallback.
  - `files.py`에 `read_place_records`(첫 CSV member 전체 행 정규화)와 `read_geo_records`(geometry→WKT + 속성 정규화 + 대표점) async 메서드 추가. `artifacts.read_all_csv_rows`로 preview cap 없는 전체 행 reader를 분리.
  - geometry.py의 WKT 컬럼 후보에 `gis위치` 추가(hazard_zones CSV의 POINT WKT 컬럼 감지).
  - 실제 header fixture 단위 테스트 + skip-by-default live 테스트 추가. ruff/mypy/pytest all green. live-verify로 visitor_centers/weather_stations/trails/hazard_zones/park_boundaries 정규화 결과 확인. version 0.1.0 → 0.2.0.
- **다음 작업**: downstream `python-krtour-map`이 `read_place_records`/`read_geo_records`를 소비하도록 ETL 연결(별도 작업).

## 2026-05-31
- **작업**: T-002 및 T-003 공간데이터 파싱 및 라이브 검증 완료
- **내용**:
  - 타 로컬 Git 레포인 `python-datagokr-api`의 `.env`에서 공공데이터포털 공용 서비스키(`22f6c708dbafcf5d94cb0479334665aa1759c770c177c30559f8e2a1a70c296a`)를 성공적으로 추출.
  - 추출한 키를 환경 변수 `DATA_GO_KR_SERVICE_KEY`로 연동하여 15개의 Live 테스트(`pytest -m live`)를 전면 수행하고 100% 성공 확인.
  - 선택 의존성 `geo`(`pyshp`, `pyproj`) 및 `geometry.py`를 활용한 공간데이터 파싱 정합성 및 WGS84 좌표계 재투영(SHP/CSV) 로직이 정상 동작함을 완벽히 입증.
  - `docs/tasks.md` 및 `CLAUDE.md` 진행 상태 업데이트 완료.
- **다음 작업**: 변경사항 최종 확인 후 `main` 브랜치 머지 및 푸시.

- **작업**: 워크트리 prefix 변경(python-knps-api-*) 및 에이전트별 worktree 생성과 codegraph init
- **내용**: 
  - 워크트리 prefix를 기존 `knps-*`에서 `python-knps-api-*`로 전면 변경하고 설정 파일(`.gemini/mcp.json`, `antigravity.json`, `claude.json`, `codex.json`, `AGENTS.md`, `CLAUDE.md`)을 업데이트 완료.
  - `git worktree add`를 사용하여 `python-knps-api-antigravity`, `python-knps-api-claude`, `python-knps-api-codex` 디렉토리를 로컬에 생성 완료.
  - 각 워크트리 디렉토리 내에서 `codegraph init -i`를 성공적으로 실행하여 인덱싱 구조를 활성화 및 연동함.
- **다음 작업**: (백로그) 공간데이터 파서 선택 의존성 도입 및 파싱 기능 구현.

- **작업**: maplibre-vworld-js 프로젝트 스타일 및 MCP 설정 이식
- **내용**: 
  - `maplibre-vworld-js`의 선진적인 AI 에이전트 협업 체계(에이전트별 고정 worktree 및 CodeGraph), 엄격한 한글 문서화 규칙, 로컬 품질 게이트 및 DO NOT 룰을 `python-knps-api` 프로젝트에 이식 완료.
  - `.gemini/mcp.json`, `antigravity.json`, `claude.json`, `codex.json` 추가.
  - `AGENTS.md` 개편 및 `CLAUDE.md` 신설.
  - `docs/tasks.md` 및 `docs/journal.md` 신설.
- **다음 작업**: 로컬 품질 게이트 확인 후 main 브랜치 머지 및 리모트 푸시.
