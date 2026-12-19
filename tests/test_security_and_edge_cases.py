"""보안·계약·경계조건 회귀 테스트."""

from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfoNotFoundError

import httpx
import pytest

from knps import KnpsClient, KnpsConfig, KnpsParseError, KnpsRequestError, KnpsStorageError
from knps import artifacts as artifacts_mod
from knps import debug as debug_mod
from knps import geometry as geometry_mod
from knps._http import KnpsHttp
from knps.artifacts import read_all_csv_rows, read_file_artifact
from knps.catalog import dataset_operations, file_dataset
from knps.debug import debug_error, redact_sensitive, resolve_operation_kwargs, save_fixture
from knps.geometry import extract_geometries, parse_wkt
from knps.records import HeaderIndex, normalize_place_record


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# P0: CSV (CODE) 접미사 경위도 header 감지
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dataset_key", "header_line"),
    [
        (
            "knps_visitor_centers",
            "국립공원관리번호(ID_CD),명칭_한글(KOR_NM),경도(LONGITUDE),위도(LATITUDE)",
        ),
        ("knps_weather_stations", "아이디(STN_ID),소속위치(STN_NAME),경도(LON),위도(LAT)"),
    ],
)
def test_extract_geometries_recognizes_code_suffixed_lon_lat_headers(
    dataset_key: str, header_line: str
) -> None:
    dataset = file_dataset(dataset_key)
    payload = f"{header_line}\nID1,지리산안내소,127.73,35.33\n".encode()

    collection = extract_geometries(dataset, payload)

    assert len(collection.features) == 1
    geom = collection.features[0].geometry
    assert geom is not None
    assert geom.type == "Point"
    assert geom.coordinates == (127.73, 35.33)


# ---------------------------------------------------------------------------
# P1: ZIP bomb / 손상된 ZIP / 잘린 ZIP / NUL CSV 방어
# ---------------------------------------------------------------------------


def test_read_zip_artifact_enforces_actual_decompressed_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(artifacts_mod, "_MAX_MEMBER_BYTES", 64)
    dataset = file_dataset("knps_trails")
    zip_bytes = _make_zip({"trail.csv": b"a,b\n" + b"1,2\n" * 40})

    with pytest.raises(KnpsParseError) as exc_info:
        read_file_artifact(dataset, zip_bytes)
    assert exc_info.value.failure_kind == "zip_bomb"


def test_read_zip_artifact_enforces_cumulative_byte_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(artifacts_mod, "_MAX_MEMBER_BYTES", 100)
    monkeypatch.setattr(artifacts_mod, "_MAX_TOTAL_UNCOMPRESSED_BYTES", 120)
    dataset = file_dataset("knps_trails")
    zip_bytes = _make_zip(
        {
            "a.csv": b"a,b\n" + b"1,2\n" * 18,  # 76 bytes
            "b.csv": b"a,b\n" + b"1,2\n" * 18,  # 76 bytes -> cumulative > 120
        }
    )

    with pytest.raises(KnpsParseError) as exc_info:
        read_file_artifact(dataset, zip_bytes)
    assert exc_info.value.failure_kind == "zip_bomb"


def test_extract_geometries_enforces_zip_member_byte_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(artifacts_mod, "_MAX_MEMBER_BYTES", 64)
    dataset = file_dataset("knps_trails")
    zip_bytes = _make_zip({"trail.csv": b"lon,lat\n" + b"127.1,37.1\n" * 20})

    with pytest.raises(KnpsParseError) as exc_info:
        extract_geometries(dataset, zip_bytes)
    assert exc_info.value.failure_kind == "zip_bomb"


def test_truncated_zip_with_nul_bytes_falls_back_to_binary_artifact() -> None:
    dataset = file_dataset("knps_park_boundaries")
    # ASCII + NUL bytes resembling a truncated ZIP local file header
    truncated_zip = b"PK\x03\x04\x14\x00\x00\x00\x08\x00truncated_body"

    artifact = read_file_artifact(dataset, truncated_zip, truncated=True)

    assert artifact.kind == "binary"
    assert artifact.truncated is True
    assert artifact.csv_previews == ()


def test_extract_geometries_wraps_csv_nul_error_as_knps_parse_error() -> None:
    dataset = file_dataset("knps_visitor_centers")
    payload = b"lon,lat\n127.0,37.0\x00bad\n"

    with pytest.raises(KnpsParseError) as exc_info:
        extract_geometries(dataset, payload)
    assert exc_info.value.failure_kind == "geometry"


def test_corrupted_zip_payload_raises_knps_parse_error() -> None:
    dataset = file_dataset("knps_trails")
    valid = bytearray(_make_zip({"a.csv": b"lon,lat\n127.0,37.0\n" * 10}))
    # Corrupt compressed deflate payload inside the member
    valid[40:50] = b"\xff" * 10

    with pytest.raises(KnpsParseError):
        read_file_artifact(dataset, bytes(valid))
    with pytest.raises(KnpsParseError):
        read_all_csv_rows(bytes(valid))
    with pytest.raises(KnpsParseError):
        extract_geometries(dataset, bytes(valid))


# ---------------------------------------------------------------------------
# P1: parse_wkt() 방어 (ValidationError, RecursionError, NaN/Inf)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_wkt",
    [
        "POLYGON ((0 0, 1 0), bad)",
        "POLYGON ((0 0, 1 0, 1 1, 0 0)",
        "MULTILINESTRING ((0 0, 1 1), bad)",
        "MULTIPOLYGON (((((0 0, 1 1)))))",
        "POLYGON " + "(" * 500 + "0 0" + ")" * 500,
        "POINT (nan inf)",
        "POINT (127.0 -inf)",
        "LINESTRING (nan 37.0, 128.0 inf)",
    ],
)
def test_parse_wkt_returns_none_on_malformed_or_non_finite_input(bad_wkt: str) -> None:
    assert parse_wkt(bad_wkt) is None


def test_extract_geometries_ignores_nan_and_inf_csv_coordinates() -> None:
    dataset = file_dataset("knps_visitor_centers")
    payload = "이름,경도,위도\n정상,127.5,37.5\n이상1,nan,37.5\n이상2,127.5,inf\n".encode()

    collection = extract_geometries(dataset, payload)

    assert collection.features[0].geometry is not None
    assert collection.features[1].geometry is None
    assert collection.features[2].geometry is None


# ---------------------------------------------------------------------------
# P1: place_shp .cpg allowlist (rot_13 / zlib / ANSI 949)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_cpg", ["rot_13", "zlib", "hex", "", "A" * 100])
async def test_shelter_shp_rejects_unsafe_or_oversized_cpg(bad_cpg: str) -> None:
    shapefile = pytest.importorskip("shapefile")
    CRS = pytest.importorskip("pyproj").CRS

    shp, shx, dbf = io.BytesIO(), io.BytesIO(), io.BytesIO()
    with shapefile.Writer(shp=shp, shx=shx, dbf=dbf, encoding="utf-8") as writer:
        writer.field("KOR_NM", "C", size=40)
        writer.field("SEQNO", "N", size=4)
        writer.field("LNM_ADRES", "C", size=40)
        writer.point(127.5, 37.5)
        writer.record("대피소", 1, "강원도")

    payload = _make_zip(
        {
            "p.shp": shp.getvalue(),
            "p.dbf": dbf.getvalue(),
            "p.cpg": bad_cpg.encode("utf-8"),
            "p.prj": CRS.from_epsg(4326).to_wkt().encode("utf-8"),
        }
    )

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as session:
        async with KnpsClient(session=session, max_rps=None) as client:
            with pytest.raises(KnpsParseError):
                await client.files.read_place_records("knps_shelters")


@pytest.mark.parametrize("cpg_label", ["ANSI 949", "OEM 949"])
async def test_shelter_shp_accepts_esri_prefixed_cpg(cpg_label: str) -> None:
    shapefile = pytest.importorskip("shapefile")
    CRS = pytest.importorskip("pyproj").CRS

    shp, shx, dbf = io.BytesIO(), io.BytesIO(), io.BytesIO()
    with shapefile.Writer(shp=shp, shx=shx, dbf=dbf, encoding="cp949") as writer:
        writer.field("KOR_NM", "C", size=40)
        writer.field("SEQNO", "N", size=4)
        writer.field("LNM_ADRES", "C", size=40)
        writer.point(127.5, 37.5)
        writer.record("한글대피소", 1, "강원도 인제군")

    payload = _make_zip(
        {
            "p.shp": shp.getvalue(),
            "p.dbf": dbf.getvalue(),
            "p.cpg": cpg_label.encode("ascii"),
            "p.prj": CRS.from_epsg(4326).to_wkt().encode("utf-8"),
        }
    )

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as session:
        async with KnpsClient(session=session, max_rps=None) as client:
            rows = await client.files.read_place_records("knps_shelters")

    assert len(rows) == 1
    assert rows[0].name == "한글대피소"


# ---------------------------------------------------------------------------
# P1: KnpsConfig 직접 생성 검증, env 우선순위, NaN/Inf/bool 차단
# ---------------------------------------------------------------------------


def test_direct_knps_config_enforces_https_or_loopback_and_rejects_userinfo() -> None:
    with pytest.raises(KnpsStorageError):
        KnpsConfig(rustfs_endpoint_url="http://remote.example:9000")
    with pytest.raises(KnpsStorageError):
        KnpsConfig(rustfs_endpoint_url="https://user:pass@remote.example:9000")
    with pytest.raises(KnpsStorageError):
        KnpsConfig(rustfs_endpoint_url="https://")

    valid = KnpsConfig(rustfs_endpoint_url="https://s3.example.com")
    assert valid.rustfs_endpoint_url == "https://s3.example.com"
    local = KnpsConfig(rustfs_endpoint_url="http://127.0.0.1:9000")
    assert local.rustfs_endpoint_url == "http://127.0.0.1:9000"


def test_knps_config_from_env_prefers_knps_prefix_over_rustfs_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "KNPS_RUSTFS_ACCESS_KEY",
        "KNPS_RUSTFS_ACCESS_KEY_ID",
        "RUSTFS_ACCESS_KEY",
        "RUSTFS_ACCESS_KEY_ID",
        "KRTOUR_MAP_OBJECT_STORE_ACCESS_KEY_ID",
        "KNPS_RUSTFS_SECRET_KEY",
        "KNPS_RUSTFS_SECRET_ACCESS_KEY",
        "RUSTFS_SECRET_KEY",
        "RUSTFS_SECRET_ACCESS_KEY",
        "KRTOUR_MAP_OBJECT_STORE_SECRET_ACCESS_KEY",
    ):
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setenv("KNPS_RUSTFS_ACCESS_KEY_ID", "knps-ak")
    monkeypatch.setenv("RUSTFS_ACCESS_KEY", "generic-ak")
    monkeypatch.setenv("KNPS_RUSTFS_SECRET_ACCESS_KEY", "knps-sk")
    monkeypatch.setenv("RUSTFS_SECRET_KEY", "generic-sk")

    config = KnpsConfig.from_env()
    assert config.rustfs_access_key == "knps-ak"
    assert config.rustfs_secret_key == "knps-sk"


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), -1.0, 0.0, True])
def test_knps_config_rejects_non_finite_or_bool_numeric_options(bad_value: object) -> None:
    with pytest.raises(KnpsRequestError) as exc_info:
        KnpsConfig.from_env(timeout=bad_value)  # type: ignore[arg-type]
    assert exc_info.value.failure_kind == "config"

    with pytest.raises(KnpsRequestError) as exc_info:
        KnpsConfig.from_env(max_rps=bad_value)  # type: ignore[arg-type]
    assert exc_info.value.failure_kind == "config"


# ---------------------------------------------------------------------------
# P1/P2: debug.py 경로 이탈, 문자열/트레이스백 마스킹, bool 파싱, tz fallback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_name", ["../escape", "a/b", r"a\b", "/abs", "C:evil", "..", ""])
def test_save_fixture_blocks_path_traversal_in_function_name(
    tmp_path: Path, bad_name: str
) -> None:
    with pytest.raises(ValueError):
        save_fixture(
            base_dir=tmp_path,
            function_name=bad_name,
            case_name="case",
            description="test",
            input_data={},
            request_data={},
            response_data={},
            parsed_result=None,
            processed_result=None,
        )


def test_redact_sensitive_and_debug_error_redact_strings_and_tracebacks() -> None:
    secret = "SUPER_SECRET_TOKEN_123"
    url_secret = "https://admin:TopSecretPass@s3.example.com/bucket?serviceKey=KEY999"
    assert secret not in redact_sensitive(f"Authorization: Bearer {secret}")
    assert "TopSecretPass" not in redact_sensitive(url_secret)
    assert "KEY999" not in redact_sensitive(url_secret)

    try:
        raise RuntimeError(f"failed with rustfs_secret_key={secret} on {url_secret}")
    except RuntimeError as exc:
        err = debug_error(exc)

    assert secret not in err["message"]
    assert secret not in err["traceback"]
    assert "TopSecretPass" not in err["message"]
    assert "KEY999" not in err["message"]


@pytest.mark.parametrize(
    ("raw_val", "expected"),
    [
        ("false", False),
        ("False", False),
        ("0", False),
        ("no", False),
        ("off", False),
        ("", False),
        ("true", True),
        ("1", True),
        ("yes", True),
        (False, False),
        (True, True),
    ],
)
def test_resolve_operation_kwargs_parses_bool_strings_accurately(
    raw_val: str | bool, expected: bool
) -> None:
    dataset = file_dataset("knps_lod_table_catalog")
    op = next(o for o in dataset_operations(dataset) if o.key == "download_to_rustfs")
    kwargs = resolve_operation_kwargs(
        op, dataset, {"local_path": "out.csv", "overwrite_local": raw_val}
    )
    assert kwargs["overwrite_local"] is expected


def test_seoul_now_falls_back_when_tzdata_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_missing(_key: str) -> object:
        raise ZoneInfoNotFoundError("Asia/Seoul")

    monkeypatch.setattr(debug_mod, "ZoneInfo", _raise_missing)
    now = debug_mod._seoul_now()
    assert now.utcoffset() is not None
    assert now.utcoffset().total_seconds() == 9 * 3600


# ---------------------------------------------------------------------------
# P1/P2: download_to_rustfs 기본 object_key 및 _http max_bytes / streaming retry
# ---------------------------------------------------------------------------


async def test_download_to_rustfs_default_object_key_avoids_filedownload_do(
    tmp_path: Path,
) -> None:
    local_file = tmp_path / "catalog.csv"
    client = KnpsClient()
    client.config = KnpsConfig(
        rustfs_endpoint_url="http://localhost:9000",
        rustfs_bucket="test-bucket",
        rustfs_access_key="ak",
        rustfs_secret_key="sk",
    )
    mock_s3 = MagicMock()
    with (
        patch("boto3.client", return_value=mock_s3),
        patch.object(
            client.files,
            "_fetch_dataset_bytes",
            AsyncMock(return_value=b"a,b\n1,2\n"),
        ),
    ):
        key = await client.files.download_to_rustfs("knps_lod_table_catalog", local_file)

    assert key == "datasets/knps_lod_table_catalog/knps_lod_table_catalog.csv"
    assert mock_s3.put_object.call_args.kwargs["ContentType"] != "application/octet-stream"


async def test_http_max_bytes_validation_and_zero_short_circuit() -> None:
    called = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return httpx.Response(200, content=b"hello")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as session:
        http = KnpsHttp(session=session, max_rps=None)
        assert await http.get_bytes("https://example.invalid/a", max_bytes=0) == b""
        assert called == 0

        for bad in (-1, True):
            with pytest.raises(KnpsRequestError) as exc_info:
                await http.get_bytes("https://example.invalid/a", max_bytes=bad)
            assert exc_info.value.failure_kind == "config"


async def test_streaming_retry_closes_response_before_backoff_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    attempts = 0

    class _TrackingStream(httpx.AsyncByteStream):
        def __init__(self, body: bytes) -> None:
            self._body = body

        async def __aiter__(self):  # type: ignore[no-untyped-def]
            yield self._body

        async def aclose(self) -> None:
            events.append("close")

    class _TrackingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(503, stream=_TrackingStream(b"busy"))
            return httpx.Response(200, stream=_TrackingStream(b"ok"))

    async def _fake_sleep(_seconds: float) -> None:
        events.append("sleep")

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    async with httpx.AsyncClient(transport=_TrackingTransport()) as session:
        http = KnpsHttp(session=session, max_rps=None)
        data = await http.get_bytes("https://example.invalid/file")

    assert data == b"ok"
    assert events[:2] == ["close", "sleep"]


# ---------------------------------------------------------------------------
# P2: HeaderIndex whitespace-only fallback & records _maybe_float NaN
# ---------------------------------------------------------------------------


def test_header_index_skips_whitespace_only_cell_and_falls_back() -> None:
    raw = {
        "국립공원관리번호(ID_CD)": "   ",
        "관리번호(OBJECTID)": "42",
        "명칭_한글(KOR_NM)": "지리산안내소",
        "경도(LONGITUDE)": "nan",
        "위도(LATITUDE)": "inf",
    }
    index = HeaderIndex(raw)
    assert index.lookup(("ID_CD", "OBJECTID"), ()) == "42"

    record = normalize_place_record("knps_visitor_centers", raw)
    assert record.source_id == "42"
    assert record.longitude is None
    assert record.latitude is None
    assert geometry_mod._maybe_float("NaN") is None
