"""다운로드 파일 bytes에서 geometry feature를 추출하는 helper.

SHP 파싱(``pyshp``)과 좌표 재투영(``pyproj``)은 선택 의존성(``geo`` extra)이다.
설치되지 않은 경로를 타면 설치 방법을 안내하는 :class:`KnpsParseError`를 던진다.
WKT/위경도 컬럼만 쓰는 CSV 추출은 재투영이 필요 없으면 선택 의존성 없이도 동작한다.
"""

from __future__ import annotations

import csv
import io
import itertools
import math
import re
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from .artifacts import (
    _MAX_TOTAL_UNCOMPRESSED_BYTES,
    _clean_header,
    _decode_text,
    _decode_zip_member_name,
    _read_zip_member,
)
from .exceptions import KnpsParseError
from .models import (
    FileDataset,
    GeoFeature,
    GeoFeatureCollection,
    Geometry,
    GeometryType,
)
from .records import header_looks_like_data, valid_geosite_point

WGS84 = "EPSG:4326"

# CSV에서 geometry를 담는 컬럼 후보. lowercase/strip 후 비교한다.
_WKT_HEADERS = (
    "wkt",
    "geom",
    "geometry",
    "the_geom",
    "shape",
    "geom_wkt",
    "wkt_geom",
    "gis위치",  # KNPS hazard_zones CSV: POINT(...) WKT를 담는 컬럼
)
_LON_HEADERS = ("lon", "lng", "long", "longitude", "x", "경도", "tm_x", "gis_x", "x좌표")
_LAT_HEADERS = ("lat", "latitude", "y", "위도", "tm_y", "gis_y", "y좌표")

_SHP_SUFFIX = ".shp"
_CSV_SUFFIXES = (".csv", ".txt")
_MAX_ZIP_MEMBERS = 10_000
_MAX_WKT_DEPTH = 8
_CODE_SUFFIX = re.compile(r"\(([A-Za-z][A-Za-z0-9_ ]*)\)\s*$")


@dataclass(frozen=True, slots=True)
class CsvFeatures:
    """CSV에서 차례로 읽는 geometry feature. 전체를 메모리에 올리지 않는다.

    ``features``는 한 번만 돌 수 있다. ``rows``는 ``features``가 낼 개수다.
    """

    member_name: str | None
    crs: str | None
    headers: tuple[str, ...]
    rows: int
    features: Iterator[GeoFeature]


@dataclass(frozen=True, slots=True)
class FeatureSource:
    """``read_geo_records``가 읽는 feature. SHP와 CSV를 같은 모양으로 준다.

    ``features``는 한 번만 돌 수 있다. ``header_sets``는 행마다의 속성 이름이다.
    """

    rows: int
    header_sets: Iterable[Iterable[str]]
    features: Iterable[GeoFeature]


def open_features(
    dataset: FileDataset,
    data: bytes,
    *,
    source_crs: str | None = None,
    target_crs: str | None = WGS84,
    max_features: int | None = None,
) -> FeatureSource:
    """:func:`extract_geometries`와 같은 feature를 CSV이면 한 행씩 읽으면서 준다.

    탐방로 CSV는 좌표마다 한 행이라 90만 행이 넘는다. 모두 객체로 만들어 두면 수 GB가 든다.
    파일 형식 오류는 feature를 돌기 전에 이 함수에서 난다.
    """

    source = _read_source(
        dataset,
        data,
        source_crs=source_crs,
        target_crs=target_crs,
        max_features=max_features,
    )
    if isinstance(source, CsvFeatures):
        header_sets = itertools.repeat(dict.fromkeys(source.headers), source.rows)
        return FeatureSource(source.rows, header_sets, source.features)
    return FeatureSource(
        len(source.features),
        (feature.as_dict for feature in source.features),
        source.features,
    )


def extract_geometries(
    dataset: FileDataset,
    data: bytes,
    *,
    source_crs: str | None = None,
    target_crs: str | None = WGS84,
    max_features: int | None = None,
    truncated: bool = False,
) -> GeoFeatureCollection:
    """다운로드 파일에서 geometry feature를 추출한다.

    - ZIP 안에 shapefile(``.shp``)이 있으면 ``pyshp``로 읽고 ``.prj``에서
      원본 좌표계를 감지한다.
    - 그 외에는 CSV의 WKT 컬럼 또는 위경도 컬럼에서 geometry를 만든다.

    ``source_crs``가 명시되거나 ``.prj``에서 감지되고, ``target_crs``와 다르면
    ``pyproj``로 좌표를 재투영한다. ``.prj``도 ``source_crs``도 없으면 원본 좌표를 그대로
    둔다. ``.prj``가 있는데 해석하지 못하면 ``KnpsParseError(failure_kind="crs")``를 낸다.

    ``truncated``는 호출자가 ``max_bytes``로 다운로드를 일부러 잘랐는지 여부를
    그대로 전달하는 값이다 — 잘린 bytes에서 추출한 feature 집합이 원본
    데이터셋의 일부일 뿐이라는 신호로 결과에 남긴다.
    """

    source = _read_source(
        dataset,
        data,
        source_crs=source_crs,
        target_crs=target_crs,
        max_features=max_features,
    )
    if isinstance(source, CsvFeatures):
        features = tuple(source.features)
        geometry_type = next(
            (feature.geometry.type for feature in features if feature.geometry is not None), None
        )
        collection = GeoFeatureCollection(
            dataset_key=dataset.key,
            data_go_id=dataset.data_go_id,
            member_name=source.member_name,
            geometry_type=geometry_type or dataset.geometry_type,
            source_crs=source_crs,
            crs=source.crs,
            features=features,
        )
    else:
        collection = source
    return collection.model_copy(update={"truncated": truncated}) if truncated else collection


def _read_source(
    dataset: FileDataset,
    data: bytes,
    *,
    source_crs: str | None,
    target_crs: str | None,
    max_features: int | None,
) -> GeoFeatureCollection | CsvFeatures:
    if zipfile.is_zipfile(io.BytesIO(data)):
        return _extract_from_zip(
            dataset,
            data,
            source_crs=source_crs,
            target_crs=target_crs,
            max_features=max_features,
        )
    return _open_csv(
        dataset,
        None,
        data,
        source_crs=source_crs,
        target_crs=target_crs,
        max_features=max_features,
    )


def _extract_from_zip(
    dataset: FileDataset,
    data: bytes,
    *,
    source_crs: str | None,
    target_crs: str | None,
    max_features: int | None,
) -> GeoFeatureCollection | CsvFeatures:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infolist = archive.infolist()
            if len(infolist) > _MAX_ZIP_MEMBERS:
                raise KnpsParseError(
                    f"ZIP for dataset {dataset.key} has too many members "
                    f"({len(infolist)} > {_MAX_ZIP_MEMBERS})",
                    provider=dataset.provider,
                    endpoint=dataset.key,
                    failure_kind="geometry",
                )
            names = {
                _decode_zip_member_name(info): info
                for info in infolist
                if not info.is_dir()
            }
            shp_name = next(
                (name for name in names if name.lower().endswith(_SHP_SUFFIX)),
                None,
            )
            if shp_name is not None:
                return _extract_from_shapefile(
                    dataset,
                    archive,
                    names,
                    shp_name,
                    source_crs=source_crs,
                    target_crs=target_crs,
                    max_features=max_features,
                )

            csv_name = next(
                (name for name in names if name.lower().endswith(_CSV_SUFFIXES)),
                None,
            )
            if csv_name is not None:
                csv_bytes = _read_zip_member(
                    archive,
                    names[csv_name],
                    csv_name,
                    remaining_total_bytes=_MAX_TOTAL_UNCOMPRESSED_BYTES,
                )
                return _open_csv(
                    dataset,
                    csv_name,
                    csv_bytes,
                    source_crs=source_crs,
                    target_crs=target_crs,
                    max_features=max_features,
                )
    except KnpsParseError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as error:
        raise KnpsParseError(
            f"failed to read ZIP archive for dataset {dataset.key}: {error}",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="geometry",
        ) from error

    raise KnpsParseError(
        f"no shapefile or CSV geometry source found in ZIP for dataset {dataset.key}",
        provider=dataset.provider,
        endpoint=dataset.key,
        failure_kind="geometry",
    )


# ---------------------------------------------------------------------------
# Shapefile (pyshp)
# ---------------------------------------------------------------------------


def _extract_from_shapefile(
    dataset: FileDataset,
    archive: zipfile.ZipFile,
    names: dict[str, zipfile.ZipInfo],
    shp_name: str,
    *,
    source_crs: str | None,
    target_crs: str | None,
    max_features: int | None,
) -> GeoFeatureCollection:
    shapefile = _import_pyshp(dataset)

    stem = shp_name[: -len(_SHP_SUFFIX)]
    total_read = 0

    def _read_bounded(member_name: str, info: zipfile.ZipInfo) -> bytes:
        nonlocal total_read
        payload = _read_zip_member(
            archive,
            info,
            member_name,
            remaining_total_bytes=_MAX_TOTAL_UNCOMPRESSED_BYTES - total_read,
        )
        total_read += len(payload)
        return payload

    def _sibling(suffix: str) -> io.BytesIO | None:
        for candidate in (stem + suffix, stem + suffix.upper()):
            info = names.get(candidate)
            if info is not None:
                return io.BytesIO(_read_bounded(candidate, info))
        return None

    prj_bytes = None
    prj_io = _sibling(".prj")
    if prj_io is not None:
        prj_bytes = prj_io.getvalue()

    resolved_source = source_crs or _crs_from_prj(prj_bytes, dataset)

    cpg_io = _sibling(".cpg")
    reader_kwargs: dict[str, object] = {
        "shp": io.BytesIO(_read_bounded(shp_name, names[shp_name])),
        "encoding": _dbf_encoding(None if cpg_io is None else cpg_io.getvalue()),
        "encodingErrors": "replace",
    }
    dbf_io = _sibling(".dbf")
    if dbf_io is not None:
        reader_kwargs["dbf"] = dbf_io
    shx_io = _sibling(".shx")
    if shx_io is not None:
        reader_kwargs["shx"] = shx_io

    transform = _build_transform(dataset, resolved_source, target_crs)
    crs = resolved_source if transform is None else target_crs

    features: list[GeoFeature] = []
    geometry_type: str | None = None
    try:
        with shapefile.Reader(**reader_kwargs) as reader:
            field_names = [field[0] for field in reader.fields[1:]]  # [0]은 DeletionFlag
            for index, shape_record in enumerate(reader.iterShapeRecords()):
                if max_features is not None and index >= max_features:
                    break
                shape = shape_record.shape
                if shape is None or shape.shapeType == shapefile.NULL:
                    geometry = None
                else:
                    try:
                        geometry = _geometry_from_geo_interface(shape.__geo_interface__)
                    except shapefile.GeoJSON_Error:
                        geometry = None
                if geometry is not None:
                    if transform is not None:
                        geometry = _reproject_geometry(geometry, transform)
                    if geometry_type is None:
                        geometry_type = geometry.type
                properties = tuple(
                    (name, _stringify(value))
                    for name, value in zip(field_names, shape_record.record, strict=False)
                )
                features.append(GeoFeature(geometry=geometry, properties=properties))
    except shapefile.ShapefileException as error:
        raise KnpsParseError(
            f"failed to read shapefile for dataset {dataset.key}: {error}",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="geometry",
        ) from error

    return GeoFeatureCollection(
        dataset_key=dataset.key,
        data_go_id=dataset.data_go_id,
        member_name=shp_name,
        geometry_type=geometry_type or dataset.geometry_type,
        source_crs=resolved_source,
        crs=crs,
        features=tuple(features),
    )


def _geometry_from_geo_interface(geo: object) -> Geometry | None:
    if not isinstance(geo, dict):
        return None
    geo_type = geo.get("type")
    coordinates = geo.get("coordinates")
    if geo_type not in _GEOMETRY_TYPES or coordinates is None:
        return None
    return Geometry(type=geo_type, coordinates=_to_tuples(coordinates))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# CSV (WKT / 위경도 컬럼)
# ---------------------------------------------------------------------------


def _open_csv(
    dataset: FileDataset,
    member_name: str | None,
    data: bytes,
    *,
    source_crs: str | None,
    target_crs: str | None,
    max_features: int | None,
) -> CsvFeatures:
    decoded = _decode_text(data)
    if decoded is None:
        raise KnpsParseError(
            f"could not decode CSV geometry source for dataset {dataset.key}",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="geometry",
        )
    text, encoding = decoded
    if "\x00" in text:
        raise KnpsParseError(
            f"binary/NUL bytes found in CSV geometry source for dataset {dataset.key}",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="geometry",
        )
    # 디코드한 전체 text는 원본보다 크다. 검사만 하고 놓은 뒤 bytes에서 조금씩 다시 읽는다.
    del decoded, text

    def read_rows() -> Iterator[list[str]]:
        # newline은 StringIO와 같은 "\n"이다. 따옴표 안 줄바꿈을 바꾸지 않는다.
        return csv.reader(io.TextIOWrapper(io.BytesIO(data), encoding=encoding, newline="\n"))

    # 파일 끝까지 먼저 한 번 읽는다. 깨진 CSV는 앞쪽 행을 내주기 전에 실패해야 한다.
    try:
        counted = read_rows()
        header_row = next(counted, None)
        data_rows = sum(1 for _ in counted)
    except csv.Error as error:
        raise KnpsParseError(
            f"failed to parse CSV geometry source for dataset {dataset.key}: {error}",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="geometry",
        ) from error
    if header_row is None:
        raise KnpsParseError(
            f"empty CSV geometry source for dataset {dataset.key}",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="geometry",
        )

    headers = [_clean_header(value, index) for index, value in enumerate(header_row)]
    lowered = [header.strip().lower() for header in headers]
    wkt_index = None if dataset.key == "geosites" else _first_index(lowered, _WKT_HEADERS)
    lon_index = _first_index(lowered, _LON_HEADERS)
    lat_index = _first_index(lowered, _LAT_HEADERS)

    if wkt_index is None and (lon_index is None or lat_index is None):
        # header 행 자리에 값이 왔으면(header 없는 CSV) 그 값을 메시지에 싣지 않는다.
        described = (
            f"header row looks like data — {len(headers)} column names withheld"
            if any(header_looks_like_data(header) for header in headers)
            else f"headers={headers}"
        )
        raise KnpsParseError(
            f"no WKT or lon/lat columns found in CSV for dataset {dataset.key} ({described})",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="geometry",
        )

    transform = _build_transform(dataset, source_crs, target_crs)
    crs = source_crs if transform is None else target_crs

    if max_features is not None:
        data_rows = min(data_rows, max(max_features, 0))

    def read_features() -> Iterator[GeoFeature]:
        for raw_row in itertools.islice(read_rows(), 1, 1 + data_rows):
            geometry = _csv_row_geometry(
                raw_row, wkt_index, lon_index, lat_index, geosite=dataset.key == "geosites"
            )
            if geometry is not None and transform is not None:
                geometry = _reproject_geometry(geometry, transform)
            properties = tuple(
                (header, _stringify(raw_row[index]) if index < len(raw_row) else None)
                for index, header in enumerate(headers)
            )
            yield GeoFeature(geometry=geometry, properties=properties)

    return CsvFeatures(member_name, crs, tuple(headers), data_rows, read_features())


def _csv_row_geometry(
    row: list[str],
    wkt_index: int | None,
    lon_index: int | None,
    lat_index: int | None,
    *,
    geosite: bool = False,
) -> Geometry | None:
    if wkt_index is not None and wkt_index < len(row):
        value = row[wkt_index].strip()
        if value:
            geometry = parse_wkt(value)
            if geometry is not None:
                return geometry
    if lon_index is not None and lat_index is not None:
        if lon_index < len(row) and lat_index < len(row):
            lon = _maybe_float(row[lon_index])
            lat = _maybe_float(row[lat_index])
            if geosite and not valid_geosite_point(lon, lat):
                return None
            if lon is not None and lat is not None:
                return Geometry(type="Point", coordinates=(lon, lat))
    return None


# ---------------------------------------------------------------------------
# WKT 파서 (순수 Python)
# ---------------------------------------------------------------------------

_WKT_KEYWORDS: dict[str, GeometryType] = {
    "POINT": "Point",
    "MULTIPOINT": "MultiPoint",
    "LINESTRING": "LineString",
    "MULTILINESTRING": "MultiLineString",
    "POLYGON": "Polygon",
    "MULTIPOLYGON": "MultiPolygon",
}
_WKT_HEAD = re.compile(r"^\s*([A-Za-z]+?)\s*(?:ZM?|M)?\s*(\(.*\)|EMPTY)\s*$", re.DOTALL)


def parse_wkt(text: str) -> Geometry | None:
    """WKT 문자열을 :class:`Geometry`로 파싱한다. 인식 못하면 ``None``."""

    match = _WKT_HEAD.match(text)
    if match is None:
        return None
    keyword = match.group(1).upper()
    geometry_type = _WKT_KEYWORDS.get(keyword)
    if geometry_type is None:
        return None
    body = match.group(2)
    if body == "EMPTY":
        return None

    node = _parse_group(body)
    if node is None:
        return None
    if geometry_type == "Point":
        position = _first_position(node)
        if position is None:
            return None
        return Geometry(type="Point", coordinates=position)
    if geometry_type in ("MultiPoint", "LineString"):
        positions = tuple(_flatten_positions(node))
        if not positions:
            return None
        return Geometry(type=geometry_type, coordinates=positions)
    if not node:
        return None
    try:
        return Geometry(type=geometry_type, coordinates=node)  # type: ignore[arg-type]
    except ValidationError:
        return None


def _parse_group(text: str, *, _depth: int = 0) -> object:
    """괄호 구조를 중첩 tuple로 파싱한다. 잎(leaf)은 위치 tuple이다."""

    if _depth > _MAX_WKT_DEPTH:
        return None
    stripped = text.strip()
    if stripped.startswith("("):
        if not stripped.endswith(")"):
            return None
        inner = stripped[1:-1]
        parts = _split_top_level(inner)
        if parts is None:
            return None
        if any("(" in part for part in parts):
            children = [_parse_group(part, _depth=_depth + 1) for part in parts]
            if any(child is None for child in children):
                return None
            return tuple(children)
        positions = [_parse_position(part) for part in parts]
        return tuple(position for position in positions if position is not None)
    return _parse_position(stripped)


def _split_top_level(text: str) -> list[str] | None:
    """괄호 깊이 0의 콤마를 기준으로 분리한다. 괄호 짝이 맞지 않으면 None."""

    parts: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(text):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return None
        elif char == "," and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    if depth != 0:
        return None
    parts.append(text[start:])
    return parts


def _parse_position(token: str) -> tuple[float, ...] | None:
    numbers = token.split()
    if len(numbers) < 2:
        return None
    try:
        x = float(numbers[0])
        y = float(numbers[1])
    except ValueError:
        return None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    return (x, y)


def _flatten_positions(node: object) -> list[tuple[float, ...]]:
    if _is_position(node):
        return [node]  # type: ignore[list-item]
    if isinstance(node, tuple):
        result: list[tuple[float, ...]] = []
        for child in node:
            result.extend(_flatten_positions(child))
        return result
    return []


def _first_position(node: object) -> tuple[float, ...] | None:
    positions = _flatten_positions(node)
    return positions[0] if positions else None


def _is_position(node: object) -> bool:
    return (
        isinstance(node, tuple)
        and bool(node)
        and all(isinstance(item, (int, float)) for item in node)
    )


# ---------------------------------------------------------------------------
# CRS / 재투영 (pyproj)
# ---------------------------------------------------------------------------


def _build_transform(
    dataset: FileDataset,
    source_crs: str | None,
    target_crs: str | None,
) -> Callable[[float, float], tuple[float, float]] | None:
    if source_crs is None or target_crs is None or source_crs == target_crs:
        return None
    pyproj = _import_pyproj(dataset)
    transformer = pyproj.Transformer.from_crs(source_crs, target_crs, always_xy=True)

    def _transform(x: float, y: float) -> tuple[float, float]:
        new_x, new_y = transformer.transform(x, y)
        return (float(new_x), float(new_y))

    return _transform


def _reproject_geometry(
    geometry: Geometry,
    transform: Callable[[float, float], tuple[float, float]],
) -> Geometry:
    coordinates = _transform_coordinates(geometry.coordinates, transform)
    return Geometry(type=geometry.type, coordinates=coordinates)  # type: ignore[arg-type]


def _transform_coordinates(
    node: object,
    transform: Callable[[float, float], tuple[float, float]],
) -> object:
    if _is_position(node):
        position: tuple[float, ...] = node  # type: ignore[assignment]
        return transform(position[0], position[1])
    if isinstance(node, tuple):
        return tuple(_transform_coordinates(child, transform) for child in node)
    return node


_DEFAULT_DBF_ENCODING = "cp949"
# EUC-KR·ASCII 선언은 cp949로 읽는다 — 한국 GIS 도구는 ``EUC-KR``이라 적고 cp949(UHC) byte를
# 쓰는 일이 흔하고, 둘 다 cp949의 부분집합이라 잃는 것이 없다(엄격한 euc_kr은 확장 한글을 버린다).
# ``.cpg``는 다운로드 파일(신뢰 불가)이다. ``codecs.lookup``은 ``rot13``·``zlib_codec``·``utf-16``
# 같은 DBF에 맞지 않는 codec도 받으므로 쓰지 않고, 아는 code page만 허용한다.
_CPG_ENCODINGS: dict[str, str] = {
    "utf-8": "utf-8",
    "utf8": "utf-8",
    "65001": "utf-8",
    "cp949": "cp949",
    "949": "cp949",
    "ms949": "cp949",
    "uhc": "cp949",
    "euc-kr": "cp949",
    "euc_kr": "cp949",
    "euckr": "cp949",
    "ks_c_5601-1987": "cp949",
    "51949": "cp949",
    "cp1252": "cp1252",
    "1252": "cp1252",
    "iso-8859-1": "latin-1",
    "iso8859-1": "latin-1",
    "latin1": "latin-1",
    "28591": "latin-1",
    "ascii": "cp949",
    "us-ascii": "cp949",
    "20127": "cp949",
}
_MAX_CPG_BYTES = 64


def _dbf_encoding(cpg_bytes: bytes | None) -> str:
    """``.cpg``(DBF code page 선언)가 가리키는 Python codec. 없거나 모르면 cp949.

    KNPS 자체 SHP는 대개 ``.cpg`` 없이 cp949다. 한국보호지역(WDPA 형식) SHP처럼
    ``.cpg``로 ``UTF-8``을 선언한 파일을 cp949로 읽으면 한글 이름이 전부 mojibake가
    되고 ``replace``로 일부 byte가 영구히 사라진다(2026-11-27 실측, ``ORIG_NAME``).
    """

    if not cpg_bytes or len(cpg_bytes) > _MAX_CPG_BYTES:
        return _DEFAULT_DBF_ENCODING
    declared = cpg_bytes.decode("ascii", errors="ignore").strip().lower()
    # ESRI는 ``ANSI 949``·``OEM 949`` 같은 표기도 쓴다.
    for prefix in ("ansi", "oem"):
        if declared.startswith(prefix):
            declared = declared[len(prefix) :].strip()
    return _CPG_ENCODINGS.get(declared, _DEFAULT_DBF_ENCODING)


_WGS84_GEOGCS = re.compile(
    r'^GEOGCS\[\s*"(?:GCS_WGS_1984|WGS 84|WGS84|WGS_1984)"', re.IGNORECASE
)


def _crs_from_prj(prj_bytes: bytes | None, dataset: FileDataset) -> str | None:
    """``.prj``의 좌표계. ``.prj``가 없으면 None(좌표계 모름)이다.

    ``.prj``가 **있는데** 해석하지 못하면(깨진 WKT·빈 파일) 원본 좌표를 그대로 두지 않고
    :class:`KnpsParseError`(``failure_kind="crs"``)를 낸다 — 투영 좌표(예: EPSG:5186 미터)를
    경위도로 내보내는 틀린 좌표가 실패한 수집보다 나쁘다. 투영이 없는 WGS84 지리좌표
    선언(``GEOGCS["GCS_WGS_1984"…]``, ``PROJCS`` 없음)은 ``pyproj`` 없이 ``EPSG:4326``으로 읽는다.
    그 밖의 ``.prj``를 해석해야 하는데 ``pyproj``가 없으면 ``failure_kind="dependency"``다.
    BOM이 붙은 ``.prj``(``utf-8-sig``)도 읽는다.
    """

    if prj_bytes is None:
        return None
    text = prj_bytes.decode("utf-8-sig", errors="replace").strip()
    if _WGS84_GEOGCS.match(text) and "PROJCS" not in text.upper():
        return WGS84
    pyproj = _import_pyproj(dataset)
    try:
        if not text:
            raise ValueError("empty .prj")
        crs = pyproj.CRS.from_wkt(text)
    except Exception as error:  # pyproj.exceptions.CRSError 외 해석 실패 전부
        raise KnpsParseError(
            f"could not parse .prj coordinate system for dataset {dataset.key}; "
            "refusing to emit unprojected coordinates (pass source_crs to override)",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="crs",
        ) from error
    epsg = crs.to_epsg()
    return f"EPSG:{epsg}" if epsg is not None else text


# ---------------------------------------------------------------------------
# 공통 helper
# ---------------------------------------------------------------------------

_GEOMETRY_TYPES = frozenset(_WKT_KEYWORDS.values())


def _to_tuples(value: object) -> object:
    if isinstance(value, (list, tuple)):
        return tuple(_to_tuples(item) for item in value)
    return value


def _first_index(lowered: list[str], candidates: tuple[str, ...]) -> int | None:
    """후보 목록에서 일치하는 첫 header index를 찾는다.

    완전 일치(``경도``, ``lon`` 등)를 먼저 보고, 없으면 KNPS CSV의
    ``한글명(CODE)`` 접미사 형식(``경도(LONGITUDE)``, ``위도(LAT)`` 등)에서
    base header와 괄호 안 영문 코드를 함께 대조한다.
    """

    for candidate in candidates:
        if candidate in lowered:
            return lowered.index(candidate)

    parsed_tokens: list[tuple[str, str]] = []
    for header in lowered:
        match = _CODE_SUFFIX.search(header)
        if match is not None:
            base = header[: match.start()].strip()
            code = match.group(1).strip().lower()
            parsed_tokens.append((base, code))
        else:
            parsed_tokens.append((header, ""))

    for candidate in candidates:
        for index, (base, code) in enumerate(parsed_tokens):
            if candidate == code or candidate == base:
                return index
    return None


def _maybe_float(value: str) -> float | None:
    text = value.strip()
    if not text:
        return None
    try:
        parsed = float(text)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def _stringify(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("cp949", errors="replace")
    return str(value)


def _import_pyshp(dataset: FileDataset) -> Any:
    try:
        import shapefile  # type: ignore[import-untyped]
    except ModuleNotFoundError as error:
        raise KnpsParseError(
            "shapefile parsing requires the optional 'geo' extra "
            "(pip install python-knps-api[geo])",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="dependency",
        ) from error
    return shapefile


def _import_pyproj(dataset: FileDataset) -> Any:
    try:
        import pyproj
    except ModuleNotFoundError as error:
        raise KnpsParseError(
            "coordinate reprojection requires the optional 'geo' extra "
            "(pip install python-knps-api[geo])",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="dependency",
        ) from error
    return pyproj
