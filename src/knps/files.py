"""KNPS 파일데이터 helper."""

from __future__ import annotations

import asyncio
import io
import itertools
import logging
import math
import os
import re
import urllib.parse
import zipfile
from collections.abc import Iterable, Iterator, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Protocol

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .artifacts import read_all_csv_rows, read_file_artifact
from .catalog import file_dataset, file_datasets
from .config import KnpsConfig, _validate_rustfs_endpoint_url
from .exceptions import KnpsParseError, KnpsRequestError, KnpsStorageError
from .geometry import WGS84, FeatureSource, extract_geometries, open_features
from .models import (
    FileArtifact,
    FileDataset,
    GeoFeatureCollection,
    KnpsGeoRecord,
    KnpsPlaceRecord,
)
from .place_shp import read_shelter_shp
from .records import (
    GEO_RECORD_SCHEMAS,
    PLACE_RECORD_SCHEMAS,
    SchemaDriftMode,
    check_schema_drift,
    geometry_to_wkt,
    normalize_geo_record,
    normalize_place_record,
    representative_point,
)

_DEFAULT_PREVIEW_ROWS = 5


def _is_truncated(data: bytes, max_bytes: int | None) -> bool:
    """``max_bytes``로 다운로드가 실제로 잘렸는지 best-effort로 판단한다.

    받은 bytes 길이가 ``max_bytes``에 도달했으면(``_get_bytes_streaming``이
    그 지점에서 중단했으므로) 원본이 더 길었을 가능성이 높다고 본다. 원본이
    우연히 정확히 ``max_bytes`` 길이였을 극히 드문 경우는 false positive로
    남지만, 반대 방향(실제로 잘렸는데 완전한 것처럼 보이는 것)보다 안전하다.
    """

    return max_bytes is not None and len(data) >= max_bytes

_LINE_GEOMETRY_TYPES = frozenset({"LineString", "MultiLineString"})

# vertex 행이 만든 ``POINT (x y)`` WKT에서 좌표 추출 (#9 — trails 조립용).
_POINT_WKT = re.compile(
    r"^POINT\s*\(\s*([-+0-9.eE]+)\s+([-+0-9.eE]+)\s*\)$"
)


LINE_SEGMENT_KEY_HEADERS: dict[str, tuple[str, ...]] = {
    "knps_trails": ("공원사무소코드", "분류코드", "일련번호"),
}
"""vertex 행 dataset별 구간 자연키 header(원천 열 그대로).

탐방로 원천(2017 CSV)의 ``국립공원관리번호``는 4자리 공원사무소(1001~2101) 행에서 유효숫자
두 자리로 뭉개져 있다(``10015010001`` → ``10000000000``, 2026-12-04 실측: 13개 사무소 1,277구간이
12개 값으로 겹침). 같은 값의 vertex를 하나로 이으면 공원 전체를 훑는 단일 선이 된다. 그래서
이 dataset은 관리번호가 아니라 **언제나** 구간 자연키로 vertex를 묶는다(정상 관리번호 613개도
자연키와 1:1이라 잃는 정보가 없다). 원천이 뭉개짐을 고치거나, 오타 행 하나가 끼거나, 부분 읽기
(``max_features``)여도 id가 흔들리지 않는다. 관리번호 원값은 ``raw``에 그대로 남는다.
"""

SEGMENT_KEY_SOURCE_ID_PREFIX = "seg:"
"""구간 자연키 ``source_id`` 접두사(``seg:<사무소>:<분류>:<일련>``, 정수 부분은 정규화)."""

SOURCE_ID_RULE_RAW_KEY = "__knps_source_id_rule__"
"""자연키로 묶은 record의 ``raw``에 남기는 출처 표식(값 ``segment_key``). 원천 열은 그대로 둔다."""

BRIDGED_GAP_WARN_METERS = 500.0
"""한 구간의 끊긴 조각을 이을 때 끝점 간격이 이보다 크면 ``knps`` logger에 경고한다."""

_MAX_RUN_PERMUTATION = 4
"""조각 수가 이 이하이면 모든 순서·방향을 비교하고, 넘으면 가까운 끝점부터 탐욕적으로 잇는다."""

_METERS_PER_DEGREE = 111_320.0
_INTEGER_TEXT = re.compile(r"^[+-]?\d+(?:\.0*)?$")
_LOGGER = logging.getLogger("knps")


def _normalize_key_part(value: str) -> str:
    """자연키 값 정규화.

    정수 문자열은 ``int``로 바꾼다(``"0001"``·``"1.0"`` → ``"1"``). 그 밖은 그대로다.
    """

    text = value.strip()
    if _INTEGER_TEXT.match(text):
        return str(int(Decimal(text)))
    return text


def _segment_key(raw: Mapping[str, str | None], headers: tuple[str, ...]) -> str | None:
    parts = tuple(_normalize_key_part(raw.get(header) or "") for header in headers)
    return SEGMENT_KEY_SOURCE_ID_PREFIX + ":".join(parts) if all(parts) else None


def _gap(a: tuple[float, float], b: tuple[float, float]) -> float:
    """두 경위도 점 사이의 근사 거리(m, 경도는 위도 cos로 보정) — 순서 비교·경고용."""

    mean_lat = math.radians((a[1] + b[1]) / 2)
    return _METERS_PER_DEGREE * math.hypot((a[0] - b[0]) * math.cos(mean_lat), a[1] - b[1])


Vertex = tuple[str, str]


def _chain(
    runs: list[list[Vertex]], order: tuple[int, ...], flips: tuple[bool, ...]
) -> list[Vertex]:
    points: list[Vertex] = []
    for index, flip in zip(order, flips, strict=True):
        points.extend(reversed(runs[index]) if flip else runs[index])
    return points


def _order_runs(runs: list[list[Vertex]]) -> tuple[list[Vertex], float]:
    """파일에서 끊겨 온 한 구간의 vertex 조각들을 끝점 간격이 가장 작게 잇는다.

    돌려주는 값은 (이은 vertex, 이음 간격 중 최댓값 m)이다. 대부분은 파일 순서가 이미 이어진다
    (끝점 간격 0) — 그때는 파일 순서를 그대로 둔다. 순서·방향을 바꿔야 더 짧게 이어질 때만 바꾸고,
    같은 간격이면 덜 뒤집고 파일 순서에 가까운 쪽을 고른다. 조각이 ``_MAX_RUN_PERMUTATION``보다
    많으면 첫 조각(파일 방향)에서 시작해 가장 가까운 끝점의 조각을 차례로 붙인다(실측 최대 3조각).
    조각 **안의** 도약(원천 디지타이징 결함)은 고치지 않는다.
    """

    if len(runs) == 1:
        return runs[0], 0.0
    floats = [[(float(x), float(y)) for x, y in run] for run in runs]

    def ends(index: int, flip: bool) -> tuple[tuple[float, float], tuple[float, float]]:
        run = floats[index]
        return (run[-1], run[0]) if flip else (run[0], run[-1])

    def gaps(order: tuple[int, ...], flips: tuple[bool, ...]) -> list[float]:
        result: list[float] = []
        previous: tuple[float, float] | None = None
        for index, flip in zip(order, flips, strict=True):
            first, last = ends(index, flip)
            if previous is not None:
                result.append(_gap(previous, first))
            previous = last
        return result

    file_order = tuple(range(len(runs)))
    file_flips = (False,) * len(runs)
    if len(runs) > _MAX_RUN_PERMUTATION:
        order_list = [0]
        flip_list = [False]
        remaining = set(range(1, len(runs)))
        while remaining:
            tail = ends(order_list[-1], flip_list[-1])[1]
            index, flip = min(
                ((i, f) for i in sorted(remaining) for f in (False, True)),
                key=lambda item: (_gap(tail, ends(item[0], item[1])[0]), item[1]),
            )
            order_list.append(index)
            flip_list.append(flip)
            remaining.discard(index)
        best_order, best_flips = tuple(order_list), tuple(flip_list)
        if sum(gaps(file_order, file_flips)) <= sum(gaps(best_order, best_flips)) + 1e-6:
            best_order, best_flips = file_order, file_flips
    else:
        best: tuple[float, int, tuple[int, ...], tuple[bool, ...]] | None = None
        for order in itertools.permutations(file_order):
            for flips in itertools.product((False, True), repeat=len(runs)):
                flipped = sum(
                    len(runs[index]) for index, flip in zip(order, flips, strict=True) if flip
                )
                candidate = (sum(gaps(order, flips)), flipped, order, flips)
                if best is None or candidate[:2] < best[:2]:
                    best = candidate
        assert best is not None
        best_order, best_flips = best[2], best[3]
        # 파일 순서가 최선과 같은 간격(오차 안)이면 원천 순서를 지킨다.
        if sum(gaps(file_order, file_flips)) <= best[0] + 1e-6:
            best_order, best_flips = file_order, file_flips
    return _chain(runs, best_order, best_flips), max(gaps(best_order, best_flips))


def _assemble_line_records(
    records: Iterable[KnpsGeoRecord],
    *,
    dataset_key: str | None = None,
) -> tuple[KnpsGeoRecord, ...]:
    """vertex 단위 POINT record들을 구간 단위 LINESTRING record로 조립한다.

    trails류 CSV(#9)는 한 구간이 수천 vertex 행으로 펼쳐져 내려온다. 묶음 키는
    :data:`LINE_SEGMENT_KEY_HEADERS`가 있는 dataset이면 구간 자연키(``seg:…`` — 자연키 열이 빈
    vertex는 어느 구간인지 알 수 없어 버리고 개수를 경고), 없으면 ``source_id``다. 속성/raw는 그
    구간의 첫 vertex 행, 대표점(경위도)은 **조립된 선의 첫 점**이다. 한 구간의 vertex가 파일에서
    여러 조각으로 끊겨 오면 :func:`_order_runs`로 잇고, 이음 간격이
    :data:`BRIDGED_GAP_WARN_METERS`를 넘으면 경고한다(MultiLineString으로 남기는 것은 후속 선택지).
    POINT가 아닌 record(이미 line geometry)는 그대로 통과하고, vertex가 2개 미만이면 건너뛴다.
    """

    headers = LINE_SEGMENT_KEY_HEADERS.get(dataset_key or "")
    order: list[str] = []
    runs: dict[str, list[list[Vertex]]] = {}
    first: dict[str, KnpsGeoRecord] = {}
    passthrough: list[KnpsGeoRecord] = []
    previous: str | None = None
    unkeyed = 0
    for record in records:
        match = _POINT_WKT.match(record.geom_wkt)
        if match is None:
            passthrough.append(record)
            previous = None
            continue
        if headers is not None:
            group = _segment_key(record.raw, headers)
            if group is None:
                unkeyed += 1
                previous = None
                continue
        else:
            group = record.source_id
        if group not in runs:
            order.append(group)
            runs[group] = []
            first[group] = record
        if group != previous:
            runs[group].append([])
        runs[group][-1].append((match.group(1), match.group(2)))
        previous = group

    assembled: list[KnpsGeoRecord] = []
    bridged: list[tuple[str, float]] = []
    for group in order:
        points, max_gap = _order_runs(runs[group])
        if len(points) < 2:
            continue
        if max_gap > BRIDGED_GAP_WARN_METERS:
            bridged.append((group, max_gap))
        wkt = "LINESTRING (" + ", ".join(f"{x} {y}" for x, y in points) + ")"
        update: dict[str, object] = {
            "geom_wkt": wkt,
            "longitude": float(points[0][0]),
            "latitude": float(points[0][1]),
        }
        if headers is not None:
            update["source_id"] = group
            update["raw"] = {**first[group].raw, SOURCE_ID_RULE_RAW_KEY: "segment_key"}
        assembled.append(first[group].model_copy(update=update))
    if unkeyed:
        _LOGGER.warning(
            "KNPS dataset %s: dropped %d vertex rows without a full segment key %s",
            dataset_key,
            unkeyed,
            list(headers or ()),
        )
    if bridged:
        _LOGGER.warning(
            "KNPS dataset %s: %d segments bridged a gap over %.0f m between split vertex runs (%s)",
            dataset_key,
            len(bridged),
            BRIDGED_GAP_WARN_METERS,
            ", ".join(f"{group}={gap:.0f}m" for group, gap in bridged[:5]),
        )
    return tuple(passthrough + assembled)


def _require_rows(dataset: FileDataset, rows: int, schemas: Mapping[str, object]) -> None:
    """형식을 선언한 dataset의 파일이 데이터 행 0개면 성공으로 넘기지 않는다.

    검증된 직접 다운로드 파일이 빈 것은 정상 상태가 아니다(포털 오류 page·빈 갱신본).
    빈 tuple을 돌려주면 소비자의 snapshot 적재가 그 source를 통째로 은퇴시킬 수 있다.
    """

    if rows == 0 and dataset.key in schemas:
        raise KnpsParseError(
            f"KNPS dataset {dataset.key} file has no data rows",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="empty",
        )


def _read_place_records(
    dataset: FileDataset,
    data: bytes,
    *,
    source_crs: str | None = None,
    schema_drift: SchemaDriftMode = "raise",
) -> tuple[KnpsPlaceRecord, ...]:
    """CSV 또는 대피소 SHP bytes를 typed place record로 정규화한다.

    `asyncio.to_thread`로만 호출한다 — 전체 CSV 파싱 + 행별 정규화가
    이벤트 루프를 막을 만큼 무거울 수 있다(#9 knps_trails 실측 참고).
    """

    if dataset.key == "knps_shelters":
        shp_records = read_shelter_shp(
            dataset, data, source_crs=source_crs, schema_drift=schema_drift
        )
        if shp_records is not None:
            return shp_records

    if source_crs is not None:
        raise KnpsParseError(
            "source_crs is only supported for shelter SHP place records",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="geometry",
        )
    _member, rows = read_all_csv_rows(data)
    _require_rows(dataset, len(rows), PLACE_RECORD_SCHEMAS)
    check_schema_drift(
        dataset.key,
        rows,
        PLACE_RECORD_SCHEMAS.get(dataset.key, {}),
        mode=schema_drift,
        provider=dataset.provider,
    )
    return tuple(normalize_place_record(dataset.key, row) for row in rows)


def _normalize_geo_records(
    dataset: FileDataset,
    source: FeatureSource,
    *,
    schema_drift: SchemaDriftMode = "raise",
    max_features: int | None = None,
) -> tuple[KnpsGeoRecord, ...]:
    """geometry feature를 typed geo record로 정규화하고 필요시 조립한다 (동기, CPU-bound).

    vertex 행은 한 행씩 읽어 바로 구간에 붙인다. 행마다 만든 객체를 모아 두지 않는다.

    `asyncio.to_thread`로만 호출한다 — feature 수가 많으면(trails류 CSV는
    코스당 수천 vertex 행, #9 실측 910,110행) WKT 변환 + Pydantic 정규화 +
    `_assemble_line_records`의 정규식 재매칭이 이벤트 루프를 막을 만큼
    무거울 수 있다.
    """

    if max_features != 0:
        _require_rows(dataset, source.rows, GEO_RECORD_SCHEMAS)
    check_schema_drift(
        dataset.key,
        source.header_sets,
        GEO_RECORD_SCHEMAS.get(dataset.key, {}),
        mode=schema_drift,
        provider=dataset.provider,
    )
    records = (
        normalize_geo_record(
            dataset.key,
            geometry_to_wkt(feature.geometry),
            feature.as_dict,
            centroid=representative_point(feature.geometry),
        )
        for feature in source.features
        if feature.geometry is not None
    )
    if dataset.geometry_type in _LINE_GEOMETRY_TYPES:
        # trails류 CSV는 코스별 vertex 단위 행이라 행=POINT record가 된다
        # (#9 — knps_trails 실측 910,110 vertex 행). 카탈로그가 선언한
        # geometry 계약(LineString)에 맞게 source_id 단위로 조립한다.
        vertices = total = 0

        def counted() -> Iterator[KnpsGeoRecord]:
            nonlocal vertices, total
            for record in records:
                total += 1
                vertices += _POINT_WKT.match(record.geom_wkt) is not None
                yield record

        assembled = _assemble_line_records(counted(), dataset_key=dataset.key)
        if vertices and len(assembled) == total - vertices:
            # vertex 행은 있는데 코스가 하나도 안 묶였다 — 코스 id 열이 있어도 값이 전부 비면
            # 행마다 hash id가 되어 모든 코스가 vertex 1개짜리다. 0건을 성공으로 넘기지 않는다.
            raise KnpsParseError(
                f"KNPS dataset {dataset.key}: {vertices} vertex rows but no course could be "
                "assembled (course id column blank in every row?)",
                provider=dataset.provider,
                endpoint=dataset.key,
                failure_kind="empty",
            )
        return assembled
    return tuple(records)


class _DownloadHttp(Protocol):
    async def get_bytes(
        self,
        url: str,
        *,
        max_bytes: int | None = None,
        provider: str = "data.go.kr",
        endpoint: str | None = None,
    ) -> bytes: ...


class _FileClient(Protocol):
    @property
    def _http(self) -> _DownloadHttp: ...

    @property
    def config(self) -> KnpsConfig: ...

    @property
    def schema_drift(self) -> SchemaDriftMode: ...


class FileDataNamespace:
    """파일데이터 catalog와 다운로드 primitive."""

    def __init__(self, client: _FileClient) -> None:
        self._client = client

    def datasets(self, category: str | None = None) -> tuple[FileDataset, ...]:
        """정리된 파일데이터 목록을 반환한다."""

        return file_datasets(category)

    def dataset(self, key: str) -> FileDataset:
        """파일데이터 key 또는 data.go.kr ID로 catalog 항목을 반환한다."""

        return file_dataset(key)

    async def download(self, key: str, *, max_bytes: int | None = None) -> bytes:
        """검증된 직접 다운로드 URL에서 파일 bytes를 가져온다."""

        return await self._fetch_dataset_bytes(file_dataset(key), max_bytes=max_bytes)

    async def _fetch_dataset_bytes(
        self,
        dataset: FileDataset,
        *,
        max_bytes: int | None = None,
    ) -> bytes:
        """이미 lookup된 ``FileDataset``에서 bytes를 가져오는 내부 helper."""

        if not dataset.download_url:
            raise KnpsRequestError(
                f"download_url is not verified for dataset {dataset.key}",
                provider=dataset.provider,
                endpoint=dataset.key,
                failure_kind="catalog",
            )
        http = self._client._http
        return await http.get_bytes(
            dataset.download_url,
            max_bytes=max_bytes,
            provider=dataset.provider,
            endpoint=dataset.key,
        )

    def inspect_bytes(
        self,
        key: str,
        data: bytes,
        *,
        preview_rows: int = _DEFAULT_PREVIEW_ROWS,
    ) -> FileArtifact:
        """다운로드 bytes를 파일 구조/CSV preview DTO로 변환한다."""

        return read_file_artifact(
            file_dataset(key),
            data,
            preview_rows=preview_rows,
        )

    async def download_artifact(
        self,
        key: str,
        *,
        preview_rows: int = _DEFAULT_PREVIEW_ROWS,
        max_bytes: int | None = None,
    ) -> FileArtifact:
        """파일을 다운로드한 뒤 Pydantic DTO로 읽는다.

        ``max_bytes``로 다운로드를 잘라낼 수 있다. ZIP/CSV가 잘리면 reader가
        ``binary``로 fallback하거나 partial preview만 반환할 수 있으니, 큰
        파일을 빠르게 살펴볼 때만 사용한다.

        ``download`` + ``inspect_bytes``를 따로 호출하면 catalog lookup이 두 번
        일어나는데, 이 메서드는 lookup을 한 번만 수행한다.
        """

        dataset = file_dataset(key)
        data = await self._fetch_dataset_bytes(dataset, max_bytes=max_bytes)
        return await asyncio.to_thread(
            read_file_artifact,
            dataset,
            data,
            preview_rows=preview_rows,
            truncated=_is_truncated(data, max_bytes),
        )

    def extract_geometries(
        self,
        key: str,
        data: bytes,
        *,
        source_crs: str | None = None,
        target_crs: str | None = WGS84,
        max_features: int | None = None,
    ) -> GeoFeatureCollection:
        """다운로드 bytes에서 geometry feature를 추출한다.

        SHP(``pyshp``)와 좌표 재투영(``pyproj``)은 선택 의존성(``geo`` extra)이다.
        ``source_crs``가 주어지거나 shapefile ``.prj``에서 감지되고 ``target_crs``와
        다르면 좌표를 재투영한다.
        """

        return extract_geometries(
            file_dataset(key),
            data,
            source_crs=source_crs,
            target_crs=target_crs,
            max_features=max_features,
        )

    async def download_geometries(
        self,
        key: str,
        *,
        source_crs: str | None = None,
        target_crs: str | None = WGS84,
        max_features: int | None = None,
        max_bytes: int | None = None,
    ) -> GeoFeatureCollection:
        """파일을 다운로드한 뒤 geometry feature로 추출한다.

        ``download`` + ``extract_geometries``를 따로 호출하는 것과 같지만 catalog
        lookup을 한 번만 수행한다.
        """

        dataset = file_dataset(key)
        data = await self._fetch_dataset_bytes(dataset, max_bytes=max_bytes)
        return await asyncio.to_thread(
            extract_geometries,
            dataset,
            data,
            source_crs=source_crs,
            target_crs=target_crs,
            max_features=max_features,
            truncated=_is_truncated(data, max_bytes),
        )

    async def download_to_rustfs(
        self,
        key: str,
        local_path: str | Path,
        *,
        object_key: str | None = None,
        overwrite_local: bool = True,
        max_bytes: int | None = None,
    ) -> str:
        """검증된 직접 다운로드 URL에서 파일 bytes를 다운로드하여 로컬에 저장하고,
        S3 호환 객체 저장소(RustFS)에도 동시에 저장합니다.

        S3(RustFS) 업로드 성공 후 최종 저장된 object_key를 반환합니다.
        """
        # 1. 카탈로그·로컬 경로·RustFS 설정 사전 검증 (실패 시 다운로드/디스크 쓰기 회피)
        dataset = file_dataset(key)
        path = Path(local_path)
        if path.exists() and not overwrite_local:
            raise KnpsStorageError(
                f"Local file already exists at {path} and overwrite_local is False",
                provider="local",
                endpoint=key,
                failure_kind="local_write",
            )

        config = self._client.config
        if not config.rustfs_endpoint_url:
            raise KnpsStorageError(
                "RustFS endpoint URL is not configured.",
                provider="rustfs",
                endpoint=key,
                failure_kind="config",
            )
        _validate_rustfs_endpoint_url(config.rustfs_endpoint_url)
        if not config.rustfs_access_key or not config.rustfs_secret_key:
            raise KnpsStorageError(
                "RustFS access key/secret key is not configured.",
                provider="rustfs",
                endpoint=key,
                failure_kind="config",
            )

        # 2. 데이터셋 다운로드
        data = await self._fetch_dataset_bytes(dataset, max_bytes=max_bytes)

        # 3. 로컬 저장
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(path.write_bytes, data)
        except OSError as exc:
            raise KnpsStorageError(
                f"Failed to write local file at {path}: {exc}",
                provider="local",
                endpoint=key,
                failure_kind="local_write",
            ) from exc

        # 4. RustFS(S3) 클라이언트 초기화
        try:
            s3_client = await asyncio.to_thread(
                boto3.client,
                "s3",
                endpoint_url=config.rustfs_endpoint_url,
                aws_access_key_id=config.rustfs_access_key,
                aws_secret_access_key=config.rustfs_secret_key,
                region_name=config.rustfs_region,
            )
        except BotoCoreError as exc:
            raise KnpsStorageError(
                f"Failed to initialize boto3 S3 client: {exc}",
                provider="rustfs",
                endpoint=key,
                failure_kind="client_init",
            ) from exc

        try:
            # 5. object_key 결정
            if not object_key:
                parsed = urllib.parse.urlparse(dataset.download_url or "")
                filename = os.path.basename(parsed.path)
                if not filename or filename.lower().endswith(".do"):
                    if zipfile.is_zipfile(io.BytesIO(data)):
                        ext = "zip"
                    elif dataset.formats:
                        ext = dataset.formats[0].lower()
                    else:
                        ext = "dat"
                    filename = f"{key}.{ext}"
                object_key = f"datasets/{key}/{filename}"

            # 5. RustFS(S3) 업로드
            try:
                import mimetypes

                content_type, _ = mimetypes.guess_type(object_key)
                if not content_type:
                    content_type = "application/octet-stream"

                await asyncio.to_thread(
                    s3_client.put_object,
                    Bucket=config.rustfs_bucket or "knps",
                    Key=object_key,
                    Body=data,
                    ContentType=content_type,
                )
            except (BotoCoreError, ClientError) as exc:
                raise KnpsStorageError(
                    f"Failed to upload data to RustFS (bucket: {config.rustfs_bucket}, "
                    f"key: {object_key}): {exc}",
                    provider="rustfs",
                    endpoint=key,
                    failure_kind="upload",
                ) from exc
        finally:
            s3_client.close()

        return object_key

    async def read_place_records(
        self,
        key: str,
        *,
        max_bytes: int | None = None,
        source_crs: str | None = None,
    ) -> tuple[KnpsPlaceRecord, ...]:
        """Point dataset을 다운로드해 typed :class:`KnpsPlaceRecord`로 정규화한다.

        preview가 아니라 첫 CSV member의 **모든 행**을 읽는다. 행 단위로
        :func:`knps.records.normalize_place_record`가 코드 우선 → 순한글 fallback
        으로 필드를 추출하며, 실제 식별자가 없는 행도 버리지 않고 행 해시
        ``source_id``로 보존한다.
        대피소 중첩 SHP는 Point만 읽고 유효한 PRJ 또는 명시적 source_crs를
        요구한다. 전역 ID_CD/STN_ID는 보존하고 로컬 ID만 멤버 경로로 범위를
        한정한다. source_member에 출처를 남긴다. CSV 및 다른 dataset의 geometry
        선택 의미는 변경하지 않는다. SHP 외의 place 경로는 명시적 source_crs를
        무시하지 않고 KnpsParseError로 거부한다.
        """

        dataset = file_dataset(key)
        data = await self._fetch_dataset_bytes(dataset, max_bytes=max_bytes)
        return await asyncio.to_thread(
            _read_place_records,
            dataset,
            data,
            source_crs=source_crs,
            schema_drift=self._client.schema_drift,
        )

    async def read_geo_records(
        self,
        key: str,
        *,
        source_crs: str | None = None,
        target_crs: str | None = WGS84,
        max_features: int | None = None,
        max_bytes: int | None = None,
    ) -> tuple[KnpsGeoRecord, ...]:
        """공간 dataset을 다운로드해 typed :class:`KnpsGeoRecord`로 정규화한다.

        :meth:`download_geometries`와 같은 geometry feature를 차례로 읽으면서 각 feature의
        geometry를 WKT로 변환하고 속성을 정규화한다. geometry가 없는 feature는
        ``geom_wkt``를 만들 수 없으므로 건너뛴다. SHP polygon dataset은 ``geo``
        extra(``pyshp``/``pyproj``)가 없으면 :class:`KnpsParseError`가 난다.
        """

        dataset = file_dataset(key)
        data = await self._fetch_dataset_bytes(dataset, max_bytes=max_bytes)

        def read() -> tuple[KnpsGeoRecord, ...]:
            source = open_features(
                dataset,
                data,
                source_crs=source_crs,
                target_crs=target_crs,
                max_features=max_features,
            )
            return _normalize_geo_records(
                dataset,
                source,
                schema_drift=self._client.schema_drift,
                max_features=max_features,
            )

        return await asyncio.to_thread(read)
