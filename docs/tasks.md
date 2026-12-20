# Tasks

이 문서는 `python-knps-api` 프로젝트의 작업 백로그와 진행 상황을 관리한다.

## 작업 진행 상태

- [x] T-001: maplibre-vworld-js 프로젝트 스타일 및 MCP 설정 이식
- [x] T-002: 공간데이터 파서 선택 의존성(`geo`) 도입 및 geometry parsing 구현
- [x] T-003: Live API를 이용한 data.go.kr ID 및 상세 URL 검증
- [x] T-004: 워크트리 prefix 변경(python-knps-api-*) 및 에이전트별 worktree 생성과 codegraph init
- [x] T-005: 파일 dataset typed·정규화 record API(`read_place_records`/`read_geo_records`, `KnpsPlaceRecord`/`KnpsGeoRecord`, `knps.records` normalizer) 추가
- [x] T-006: RustFS(S3 호환) 연동 및 로컬 이중 저장 구현

- [x] T-007: 공통 AsyncTokenBucket·전체 HTTP TPS 적용, 적대적 리뷰 2인 및 live E2E 검증.

- [ ] T-008: #17 대피소 SHP Point 파서: 합성 구현(#18) 완료, 2026-11-09 공식 원본 확인·현재 배포본 지원·카탈로그 verified. Map 운영 적재·검색 확인 대기.
- [x] T-009: 국가지질공원 지질명소 파일(15137890) 및 장소·공간 레코드 검증
- [x] T-010 지질명소 좌표 범위와 WKT 충돌 검증
