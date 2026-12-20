import os
from pathlib import Path

import pytest

from knps import KnpsClient
from knps.catalog import file_datasets

# 2026-05-25 live check에서 직접 다운로드 URL이 검증된 14개 dataset.
# catalog의 ``direct_download=True``와 1:1 매칭되어야 한다.
KEYLESS_DATASET_KEYS = tuple(
    dataset.key for dataset in file_datasets() if dataset.direct_download
)

POINT_CSV_DATASET_KEYS = (
    "geosites",
    "knps_visitor_centers",
    "knps_campgrounds",
    "knps_restrooms",
    "knps_cultural_resources",
    "knps_weather_stations",
)

ALL_PLACE_DATASET_KEYS = (
    *POINT_CSV_DATASET_KEYS,
    "knps_shelters",
)


@pytest.mark.live
async def test_live_keyless_download_reads_pydantic_artifact() -> None:
    async with KnpsClient(timeout=60) as client:
        artifact = await client.files.download_artifact("knps_lod_table_catalog", preview_rows=2)

    assert artifact.kind == "csv"
    assert artifact.size_bytes > 0
    assert artifact.csv_previews
    assert artifact.csv_previews[0].headers[:4] == ("테이블명", "컬럼명", "데이터타입", "참조형식")
    assert artifact.csv_previews[0].rows


@pytest.mark.live
@pytest.mark.parametrize("dataset_key", KEYLESS_DATASET_KEYS)
async def test_live_every_keyless_url_returns_artifact(dataset_key: str) -> None:
    """검증된 14개 keyless URL 모두 실제로 zip/csv 구조로 읽힌다(binary 오류 페이지 금지)."""

    async with KnpsClient(timeout=120) as client:
        artifact = await client.files.download_artifact(dataset_key, preview_rows=1)

    assert artifact.size_bytes > 0, f"{dataset_key} returned empty body"
    assert artifact.kind in {"zip", "csv"}, f"{dataset_key} fell back to {artifact.kind!r}"
    if artifact.kind == "zip":
        assert artifact.members, f"{dataset_key} ZIP has no members"
    else:
        assert artifact.csv_previews and artifact.csv_previews[0].headers
    assert artifact.dataset_key == dataset_key


@pytest.mark.live
async def test_live_shapefile_geometry_reprojects_to_wgs84() -> None:
    """공원경계 SHP ZIP을 geometry로 추출하고 WGS84로 재투영한다."""

    pytest.importorskip("shapefile")
    pytest.importorskip("pyproj")
    async with KnpsClient(timeout=120) as client:
        collection = await client.files.download_geometries("knps_park_boundaries")

    assert collection.features
    assert collection.crs == "EPSG:4326"
    first_geometry = next(
        feature.geometry for feature in collection.features if feature.geometry is not None
    )
    assert first_geometry.type in {"Polygon", "MultiPolygon"}
    # WGS84 재투영 후 한반도 경위도 범위 안에 있어야 한다.
    positions = _flatten_positions(first_geometry.coordinates)
    lon, lat = positions[0]
    assert 124.0 < lon < 132.0
    assert 33.0 < lat < 43.0


@pytest.mark.live
@pytest.mark.parametrize("dataset_key", ALL_PLACE_DATASET_KEYS)
async def test_live_read_place_records_all_datasets(dataset_key: str) -> None:
    """7개 place dataset(CSV 6종 + 공식 대피소 SHP) 모두 typed place record로 읽힌다."""

    if dataset_key == "knps_shelters":
        pytest.importorskip("shapefile")
        pytest.importorskip("pyproj")

    async with KnpsClient(timeout=120) as client:
        records = await client.files.read_place_records(dataset_key)

    assert records
    first = records[0]
    assert first.dataset_key == dataset_key
    assert first.source_id and not first.source_id.startswith("row:")
    assert first.name
    assert first.longitude is not None and 124.0 < first.longitude < 132.0
    assert first.latitude is not None and 33.0 < first.latitude < 43.0


@pytest.mark.live
@pytest.mark.parametrize("dataset_key", POINT_CSV_DATASET_KEYS)
async def test_live_download_geometries_point_csv_datasets(dataset_key: str) -> None:
    """6개 point CSV dataset 모두 경위도 열을 읽는다."""

    async with KnpsClient(timeout=120) as client:
        collection = await client.files.download_geometries(dataset_key, max_features=20)

    assert collection.features
    first_geom = next(
        (feature.geometry for feature in collection.features if feature.geometry is not None),
        None,
    )
    assert first_geom is not None
    assert first_geom.type == "Point"
    lon, lat = _flatten_positions(first_geom.coordinates)[0]
    assert 124.0 < lon < 132.0
    assert 33.0 < lat < 43.0


@pytest.mark.live
async def test_live_read_geo_records_trails() -> None:
    """실데이터에서 탐방로 vertex 행이 구간 자연키 LINESTRING으로 조립된다."""

    async with KnpsClient(timeout=120) as client:
        records = await client.files.read_geo_records("knps_trails", max_features=200)

    assert records
    first = records[0]
    assert first.dataset_key == "knps_trails"
    assert first.source_id.startswith("seg:")
    assert first.geom_wkt.startswith(("LINESTRING", "MULTILINESTRING"))
    assert first.name
    assert first.longitude is not None and 124.0 < first.longitude < 132.0
    assert first.latitude is not None and 33.0 < first.latitude < 43.0


@pytest.mark.live
async def test_live_read_geo_records_hazard_zones() -> None:
    """위험지역 CSV(GIS위치 WKT)가 typed geo record로 읽힌다."""

    async with KnpsClient(timeout=120) as client:
        records = await client.files.read_geo_records("knps_hazard_zones", max_features=50)

    assert records
    first = records[0]
    assert first.dataset_key == "knps_hazard_zones"
    assert first.geom_wkt.startswith(("POINT", "POLYGON", "MULTIPOLYGON"))
    assert first.name


@pytest.mark.live
async def test_live_read_geo_records_park_boundaries() -> None:
    """공원경계 SHP가 NPK_CD/NPK_NM과 WGS84 polygon WKT로 읽힌다."""

    pytest.importorskip("shapefile")
    pytest.importorskip("pyproj")
    async with KnpsClient(timeout=120) as client:
        records = await client.files.read_geo_records("knps_park_boundaries")

    assert records
    first = records[0]
    assert first.dataset_key == "knps_park_boundaries"
    assert first.source_id and not first.source_id.startswith("row:")
    assert first.name
    assert first.geom_wkt.startswith(("POLYGON", "MULTIPOLYGON"))


@pytest.mark.live
async def test_live_read_geo_records_protected_areas() -> None:
    """한국보호지역 WDPA SHP가 UTF-8 .cpg와 WDPA_PID/ORIG_NAME으로 읽힌다."""

    pytest.importorskip("shapefile")
    pytest.importorskip("pyproj")
    async with KnpsClient(timeout=120) as client:
        records = await client.files.read_geo_records("knps_protected_areas", max_features=50)

    assert records
    first = records[0]
    assert first.dataset_key == "knps_protected_areas"
    assert first.source_id and not first.source_id.startswith("row:")
    assert first.name
    assert first.geom_wkt.startswith(("POLYGON", "MULTIPOLYGON"))


@pytest.mark.live
async def test_live_read_geo_records_linear_facilities() -> None:
    """선형시설 SHP가 typed geo record로 읽힌다."""

    pytest.importorskip("shapefile")
    pytest.importorskip("pyproj")
    async with KnpsClient(timeout=120) as client:
        records = await client.files.read_geo_records("knps_linear_facilities", max_features=50)

    assert records
    first = records[0]
    assert first.dataset_key == "knps_linear_facilities"
    assert first.geom_wkt.startswith(("LINESTRING", "MULTILINESTRING"))


@pytest.mark.live
async def test_live_download_to_rustfs_opt_in(tmp_path: Path) -> None:
    """RustFS 환경변수가 설정된 환경에서만 실제 업로드 E2E를 검증한다."""

    required = (
        "KNPS_RUSTFS_ENDPOINT_URL",
        "KNPS_RUSTFS_ACCESS_KEY",
        "KNPS_RUSTFS_SECRET_KEY",
    )
    if not all(os.environ.get(name) for name in required):
        pytest.skip("RustFS live env vars are not configured")

    local_file = tmp_path / "knps_lod_table_catalog.csv"
    async with KnpsClient(timeout=60) as client:
        object_key = await client.files.download_to_rustfs(
            "knps_lod_table_catalog",
            local_file,
            object_key="ci-live-e2e/knps_lod_table_catalog.csv",
        )

    assert object_key == "ci-live-e2e/knps_lod_table_catalog.csv"
    assert local_file.exists() and local_file.stat().st_size > 0


def _flatten_positions(node: object) -> list[tuple[float, ...]]:
    if isinstance(node, tuple) and node and all(isinstance(item, float) for item in node):
        return [node]  # type: ignore[list-item]
    if isinstance(node, tuple):
        result: list[tuple[float, ...]] = []
        for child in node:
            result.extend(_flatten_positions(child))
        return result
    return []


@pytest.mark.live
async def test_live_geosites_full_coordinate_parity() -> None:
    async with KnpsClient(timeout=60) as client:
        places = await client.files.read_place_records("geosites")
        geo = await client.files.read_geo_records("geosites")
    assert len({r.source_id for r in places}) == len(places)
    assert len({r.source_id for r in geo}) == len(geo) > 0
    for row in places:
        assert (row.latitude is None) == (row.longitude is None)
        if not (row.raw["연번"] or "").strip():
            assert row.source_id.startswith("row:")
    assert {(r.source_id, r.longitude, r.latitude) for r in geo} == {
        (r.source_id, r.longitude, r.latitude) for r in places if r.latitude is not None
    }
