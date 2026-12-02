import io
import zipfile

import pytest

from knps.catalog import file_dataset
from knps.exceptions import KnpsParseError
from knps.geometry import extract_geometries, parse_wkt


def test_parse_wkt_point() -> None:
    geometry = parse_wkt("POINT (127.5 37.5)")
    assert geometry is not None
    assert geometry.type == "Point"
    assert geometry.coordinates == (127.5, 37.5)


def test_parse_wkt_handles_all_geometry_types() -> None:
    cases = {
        "LINESTRING (127 37, 128 38)": ("LineString", ((127.0, 37.0), (128.0, 38.0))),
        "MULTIPOINT (1 2, 3 4)": ("MultiPoint", ((1.0, 2.0), (3.0, 4.0))),
        "MULTIPOINT ((1 2),(3 4))": ("MultiPoint", ((1.0, 2.0), (3.0, 4.0))),
        "POLYGON ((0 0, 1 0, 1 1, 0 0))": (
            "Polygon",
            (((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 0.0)),),
        ),
        "MULTILINESTRING ((1 2,3 4),(5 6,7 8))": (
            "MultiLineString",
            (((1.0, 2.0), (3.0, 4.0)), ((5.0, 6.0), (7.0, 8.0))),
        ),
        "MULTIPOLYGON (((0 0,1 0,1 1,0 0)),((2 2,3 2,3 3,2 2)))": (
            "MultiPolygon",
            (
                (((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 0.0)),),
                (((2.0, 2.0), (3.0, 2.0), (3.0, 3.0), (2.0, 2.0)),),
            ),
        ),
    }
    for wkt, (expected_type, expected_coords) in cases.items():
        geometry = parse_wkt(wkt)
        assert geometry is not None, wkt
        assert geometry.type == expected_type
        assert geometry.coordinates == expected_coords


def test_parse_wkt_rejects_unknown_and_empty() -> None:
    assert parse_wkt("GARBAGE (1 2)") is None
    assert parse_wkt("POINT EMPTY") is None
    assert parse_wkt("not wkt at all") is None


def test_extract_geometries_from_csv_lon_lat_columns() -> None:
    dataset = file_dataset("knps_visitor_centers")
    payload = "이름,경도,위도\n탐방안내소,127.5,37.5\n없음,,\n".encode("cp949")

    collection = extract_geometries(dataset, payload)

    assert collection.dataset_key == "knps_visitor_centers"
    assert collection.geometry_type == "Point"
    assert collection.crs is None  # source_crs 미지정이라 재투영하지 않음
    assert len(collection.features) == 2
    first = collection.features[0]
    assert first.geometry is not None
    assert first.geometry.coordinates == (127.5, 37.5)
    assert first.as_dict == {"이름": "탐방안내소", "경도": "127.5", "위도": "37.5"}
    # 좌표가 비면 geometry는 None이지만 속성은 보존된다.
    assert collection.features[1].geometry is None
    assert collection.features[1].as_dict["이름"] == "없음"


def test_extract_geometries_from_csv_wkt_column() -> None:
    dataset = file_dataset("knps_trails")
    payload = '코스,wkt\n둘레길,"LINESTRING (127 37, 128 38)"\n'.encode()

    collection = extract_geometries(dataset, payload)

    feature = collection.features[0]
    assert feature.geometry is not None
    assert feature.geometry.type == "LineString"
    assert feature.geometry.coordinates == ((127.0, 37.0), (128.0, 38.0))


def test_extract_geometries_csv_reprojects_with_explicit_source_crs() -> None:
    pytest.importorskip("pyproj")
    dataset = file_dataset("knps_visitor_centers")
    payload = "이름,x,y\n측점,1000000,2000000\n".encode()

    collection = extract_geometries(dataset, payload, source_crs="EPSG:5179")

    assert collection.source_crs == "EPSG:5179"
    assert collection.crs == "EPSG:4326"
    point = collection.features[0].geometry
    assert point is not None
    lon, lat = point.coordinates
    assert 124.0 < lon < 132.0
    assert 33.0 < lat < 43.0


def test_extract_geometries_raises_when_no_geometry_columns() -> None:
    dataset = file_dataset("knps_lod_table_catalog")
    payload = "이름,값\n지리산,1\n".encode()

    with pytest.raises(KnpsParseError) as excinfo:
        extract_geometries(dataset, payload)
    assert excinfo.value.failure_kind == "geometry"


def test_extract_geometries_raises_for_zip_without_geometry_source() -> None:
    dataset = file_dataset("knps_trails")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("readme.pdf", b"%PDF-1.4 not a geometry")

    with pytest.raises(KnpsParseError):
        extract_geometries(dataset, buffer.getvalue())


def _build_point_shapefile_zip(*, with_prj: bool) -> bytes:
    shapefile = pytest.importorskip("shapefile")
    shp, dbf, shx = io.BytesIO(), io.BytesIO(), io.BytesIO()
    writer = shapefile.Writer(shp=shp, dbf=dbf, shx=shx, encoding="cp949")
    writer.field("name", "C")
    writer.point(1000000.0, 2000000.0)
    writer.record("지리산")
    writer.close()

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("park.shp", shp.getvalue())
        archive.writestr("park.dbf", dbf.getvalue())
        archive.writestr("park.shx", shx.getvalue())
        if with_prj:
            from pyproj import CRS

            archive.writestr("park.prj", CRS.from_epsg(5179).to_wkt())
    return buffer.getvalue()


def test_extract_geometries_from_shapefile_without_prj_keeps_source_coords() -> None:
    pytest.importorskip("shapefile")
    dataset = file_dataset("knps_park_boundaries")

    collection = extract_geometries(dataset, _build_point_shapefile_zip(with_prj=False))

    assert collection.member_name == "park.shp"
    assert collection.source_crs is None
    assert collection.crs is None
    feature = collection.features[0]
    assert feature.geometry is not None
    # .prj도 source_crs도 없으니 원본 투영 좌표가 그대로 보존된다.
    assert feature.geometry.coordinates == (1000000.0, 2000000.0)
    assert feature.as_dict == {"name": "지리산"}


def test_extract_geometries_from_shapefile_detects_prj_and_reprojects() -> None:
    pytest.importorskip("shapefile")
    pytest.importorskip("pyproj")
    dataset = file_dataset("knps_park_boundaries")

    collection = extract_geometries(dataset, _build_point_shapefile_zip(with_prj=True))

    assert collection.source_crs == "EPSG:5179"
    assert collection.crs == "EPSG:4326"
    feature = collection.features[0]
    assert feature.geometry is not None
    lon, lat = feature.geometry.coordinates
    assert 124.0 < lon < 132.0
    assert 33.0 < lat < 43.0


def test_extract_geometries_explicit_source_crs_overrides_prj() -> None:
    pytest.importorskip("shapefile")
    pytest.importorskip("pyproj")
    dataset = file_dataset("knps_park_boundaries")

    # source_crs를 target과 같게 주면 재투영을 건너뛰고 원본 좌표를 유지한다.
    collection = extract_geometries(
        dataset,
        _build_point_shapefile_zip(with_prj=True),
        source_crs="EPSG:4326",
        target_crs="EPSG:4326",
    )

    assert collection.crs == "EPSG:4326"
    feature = collection.features[0]
    assert feature.geometry is not None
    assert feature.geometry.coordinates == (1000000.0, 2000000.0)


def _with_prj(data: bytes, prj: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(buffer, "w") as archive:
        for info in source.infolist():
            archive.writestr(info.filename, source.read(info))
        archive.writestr("park.prj", prj)
    return buffer.getvalue()


@pytest.mark.parametrize("prj", [b"not a coordinate system", b"", b"PROJCS[broken"])
def test_extract_geometries_unparseable_prj_fails_instead_of_keeping_projected_coords(
    prj: bytes,
) -> None:
    pytest.importorskip("shapefile")
    pytest.importorskip("pyproj")
    dataset = file_dataset("knps_park_boundaries")
    data = _with_prj(_build_point_shapefile_zip(with_prj=False), prj)

    # 해석 못 한 .prj 옆의 미터 좌표를 경위도로 내보내지 않는다.
    with pytest.raises(KnpsParseError) as caught:
        extract_geometries(dataset, data)
    assert caught.value.failure_kind == "crs"
    assert caught.value.endpoint == "knps_park_boundaries"

    # 원천 좌표계를 아는 호출자는 source_crs로 넘어설 수 있다.
    collection = extract_geometries(dataset, data, source_crs="EPSG:5179")
    assert collection.source_crs == "EPSG:5179"
    feature = collection.features[0]
    assert feature.geometry is not None
    lon, lat = feature.geometry.coordinates
    assert 124.0 < lon < 132.0


def test_geo_feature_collection_as_geojson_roundtrip() -> None:
    dataset = file_dataset("knps_visitor_centers")
    payload = "이름,경도,위도\n탐방안내소,127.5,37.5\n".encode("cp949")

    collection = extract_geometries(dataset, payload)
    geojson = collection.as_geojson

    assert geojson["type"] == "FeatureCollection"
    features = geojson["features"]
    assert isinstance(features, list)
    feature = features[0]
    assert feature["type"] == "Feature"
    assert feature["geometry"] == {"type": "Point", "coordinates": [127.5, 37.5]}
    assert feature["properties"]["이름"] == "탐방안내소"


def test_max_features_limits_extraction() -> None:
    dataset = file_dataset("knps_visitor_centers")
    payload = "이름,경도,위도\na,1,1\nb,2,2\nc,3,3\n".encode()

    collection = extract_geometries(dataset, payload, max_features=2)

    assert len(collection.features) == 2


def test_extract_geometries_defaults_to_not_truncated() -> None:
    """``truncated``를 넘기지 않으면 완전한 다운로드로 취급한다(기본값 False)."""

    dataset = file_dataset("knps_visitor_centers")
    payload = "이름,경도,위도\na,1,1\n".encode()

    collection = extract_geometries(dataset, payload)

    assert collection.truncated is False


def test_extract_geometries_propagates_truncated_flag() -> None:
    """``max_bytes``로 잘린 bytes에서 추출했다는 신호가 결과 DTO에 남아야 한다.

    회귀 방지 대상: 잘린 다운로드에서 추출한 feature 집합이 완전한 파일에서
    추출한 것과 구분 불가능하게 반환되던 문제.
    """

    dataset = file_dataset("knps_visitor_centers")
    payload = "이름,경도,위도\na,1,1\n".encode()

    collection = extract_geometries(dataset, payload, truncated=True)

    assert collection.truncated is True
    assert len(collection.features) == 1


def _build_wdpa_polygon_zip(*, cpg: bytes | None) -> bytes:
    shapefile = pytest.importorskip("shapefile")
    shp, dbf, shx = io.BytesIO(), io.BytesIO(), io.BytesIO()
    writer = shapefile.Writer(shp=shp, dbf=dbf, shx=shx, encoding="utf-8")
    writer.field("WDPAID", "N", 18, 1)
    writer.field("ORIG_NAME", "C", 60)
    writer.poly([[(128.6, 36.0), (128.7, 36.0), (128.7, 36.1), (128.6, 36.1), (128.6, 36.0)]])
    writer.record(555571373.0, "팔공산")
    writer.close()

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("wdpa.shp", shp.getvalue())
        archive.writestr("wdpa.dbf", dbf.getvalue())
        archive.writestr("wdpa.shx", shx.getvalue())
        if cpg is not None:
            archive.writestr("wdpa.cpg", cpg)
    return buffer.getvalue()


def test_extract_geometries_honors_cpg_utf8_declaration() -> None:
    """``.cpg``가 UTF-8을 선언하면 DBF 한글을 cp949로 깨뜨리지 않는다(한국보호지역 SHP)."""

    pytest.importorskip("shapefile")
    dataset = file_dataset("knps_protected_areas")

    collection = extract_geometries(dataset, _build_wdpa_polygon_zip(cpg=b"UTF-8"))

    assert collection.features[0].as_dict["ORIG_NAME"] == "팔공산"


def test_extract_geometries_without_cpg_keeps_cp949_default() -> None:
    """``.cpg``가 없으면 종전처럼 cp949로 읽는다 — UTF-8 byte는 한글로 복원되지 않는다."""

    pytest.importorskip("shapefile")
    dataset = file_dataset("knps_protected_areas")

    collection = extract_geometries(dataset, _build_wdpa_polygon_zip(cpg=None))

    # UTF-8 "팔공산"(9 bytes)을 cp949로 읽은 값 — 종전 동작 그대로다.
    expected = "팔공산".encode().decode("cp949", errors="replace")
    assert collection.features[0].as_dict["ORIG_NAME"] == expected


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        (None, "cp949"),
        (b"", "cp949"),
        (b"UTF-8", "utf-8"),
        (b"utf8\r\n", "utf-8"),
        (b"65001", "utf-8"),
        (b"ANSI 949", "cp949"),
        (b"949", "cp949"),
        (b"EUC-KR", "cp949"),
        (b"ASCII", "cp949"),
        (b"\xef\xbb\xbfUTF-8", "utf-8"),
        (b"not-a-codec", "cp949"),
        # codecs.lookup이 받는 비텍스트·DBF 부적합 codec은 거부한다.
        (b"rot13", "cp949"),
        (b"zlib_codec", "cp949"),
        (b"utf-16", "cp949"),
        (b"UTF-8" + b" " * 100, "cp949"),
    ],
)
def test_dbf_encoding_from_cpg(declared: bytes | None, expected: str) -> None:
    from knps.geometry import _dbf_encoding

    assert _dbf_encoding(declared) == expected


def test_prj_with_utf8_bom_is_read() -> None:
    pytest.importorskip("shapefile")
    pyproj = pytest.importorskip("pyproj")
    dataset = file_dataset("knps_park_boundaries")
    prj = b"\xef\xbb\xbf" + pyproj.CRS.from_epsg(5179).to_wkt().encode()
    data = _with_prj(_build_point_shapefile_zip(with_prj=False), prj)
    collection = extract_geometries(dataset, data)
    assert collection.source_crs == "EPSG:5179"


def test_wgs84_geographic_prj_does_not_need_pyproj(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("shapefile")
    import knps.geometry as geometry

    def _no_pyproj(dataset: object) -> object:
        raise KnpsParseError("no pyproj", failure_kind="dependency")

    monkeypatch.setattr(geometry, "_import_pyproj", _no_pyproj)
    dataset = file_dataset("knps_park_boundaries")
    prj = (
        b'GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",SPHEROID["WGS_1984",6378137.0,298.257223563]],'
        b'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]'
    )
    data = _with_prj(_build_point_shapefile_zip(with_prj=False), prj)
    collection = extract_geometries(dataset, data)
    assert collection.source_crs == "EPSG:4326"
    assert collection.crs == "EPSG:4326"

    # 투영 좌표계 .prj는 pyproj가 있어야 한다 — 없으면 dependency 오류(원본 좌표를 내보내지 않음).
    projected = b'PROJCS["Korea_2000",GEOGCS["GCS_Korea_2000"]]'
    with pytest.raises(KnpsParseError) as caught:
        data = _with_prj(_build_point_shapefile_zip(with_prj=False), projected)
        extract_geometries(dataset, data)
    assert caught.value.failure_kind == "dependency"
