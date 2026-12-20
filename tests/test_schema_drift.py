"""원천 형식 변경(schema drift) 감지 회귀.

``tests/data/knps_live_headers_2026-12-02.json``은 그날 data.go.kr에서 받은 실제 파일의
**header 이름만** 담는다(값 없음). 이 header로는 검사가 조용해야 하고, 선언 필드의 header가
통째로 사라지면 :class:`KnpsSchemaDriftError`가 나야 한다.
"""

from __future__ import annotations

import csv
import io
import json
import logging
from pathlib import Path

import httpx
import pytest

from knps import KnpsClient
from knps.exceptions import KnpsParseError, KnpsSchemaDriftError
from knps.records import (
    GEO_RECORD_SCHEMAS,
    PLACE_RECORD_SCHEMAS,
    check_schema_drift,
    live,
    unverified,
)

LIVE_HEADERS: dict[str, dict[str, object]] = json.loads(
    (Path(__file__).parent / "data" / "knps_live_headers_2026-12-02.json").read_text("utf-8")
)
LIVE_HEADERS["geosites"] = {
    "path": "place_csv",
    "headers": ["연번", "지질공원명", "구분", "지질명소명",
                "위도", "경도", "대표주소", "총 면적(m2)"],
}
PLACE_CSV = sorted(k for k, v in LIVE_HEADERS.items() if v["path"] == "place_csv")
GEO = sorted(k for k, v in LIVE_HEADERS.items() if v["path"] == "geo" or k == "geosites")


def _headers(key: str) -> list[str]:
    headers = LIVE_HEADERS[key]["headers"]
    assert isinstance(headers, list)
    return [str(header) for header in headers]


def _csv(headers: list[str], rows: list[list[str]]) -> bytes:
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(headers)
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8")


def _point_row(headers: list[str]) -> list[str]:
    values = []
    for header in headers:
        if "경도" in header:
            values.append("127.5")
        elif "위도" in header:
            values.append("37.5")
        elif "고도" in header or "높이" in header:
            values.append("100")
        else:
            values.append("x")
    return values


async def _place(key: str, payload: bytes, mode: str = "raise"):
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as session:
        async with KnpsClient(session=session, max_rps=None, schema_drift=mode) as client:  # type: ignore[arg-type]
            return await client.files.read_place_records(key)


async def _geo(key: str, payload: bytes, mode: str = "raise"):
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as session:
        async with KnpsClient(session=session, max_rps=None, schema_drift=mode) as client:  # type: ignore[arg-type]
            return await client.files.read_geo_records(key)


def test_every_declared_dataset_has_a_live_header_sample() -> None:
    assert set(PLACE_RECORD_SCHEMAS) == set(PLACE_CSV)
    assert set(GEO_RECORD_SCHEMAS) == set(GEO)


@pytest.mark.parametrize("key", PLACE_CSV)
async def test_live_place_headers_pass_and_fill_every_declared_field(key: str) -> None:
    headers = _headers(key)
    rows = await _place(key, _csv(headers, [_point_row(headers)]))
    assert len(rows) == 1
    for field in PLACE_RECORD_SCHEMAS[key]:
        if field == "source_id":
            assert not rows[0].source_id.startswith("row:")
        else:
            assert getattr(rows[0], field) is not None, field


@pytest.mark.parametrize("key", GEO)
def test_live_geo_headers_pass(key: str) -> None:
    check_schema_drift(key, [_headers(key)], GEO_RECORD_SCHEMAS[key])


@pytest.mark.parametrize(
    ("key", "field"),
    [(key, field) for key in PLACE_CSV for field in PLACE_RECORD_SCHEMAS[key]],
)
async def test_renamed_place_header_is_schema_drift(key: str, field: str) -> None:
    spec = PLACE_RECORD_SCHEMAS[key][field]
    codes, korean = spec.codes, spec.names
    aliases = {code.upper() for code in codes} | set(korean)
    headers = _headers(key)
    renamed: list[str] = []
    count = 0
    for header in headers:
        base, _, code = header.partition("(")
        if code.rstrip(")").upper() in aliases or base in aliases or header in aliases:
            renamed.append(f"NEW_{count}")
            count += 1
        else:
            renamed.append(header)
    assert renamed != headers

    with pytest.raises(KnpsSchemaDriftError) as caught:
        await _place(key, _csv(renamed, [_point_row(renamed)]))

    error = caught.value
    assert field in error.missing_fields
    assert error.endpoint == key
    assert error.failure_kind == "schema_drift"
    # 낯선 header는 최대 10개까지 싣는다(앞쪽 미매핑 열이 많으면 NEW_*가 잘릴 수 있다).
    assert 0 < len(error.unmapped_keys) <= 10
    assert "NEW_0" in error.unmapped_keys or len(error.unmapped_keys) == 10
    assert error.unverified_fields == ()
    # 값은 메시지에 싣지 않는다.
    assert "127.5" not in str(error)


async def test_empty_values_in_every_row_are_not_drift() -> None:
    headers = _headers("knps_visitor_centers")
    row = ["" if "TELNO" in header else value for header, value in zip(
        headers, _point_row(headers), strict=True
    )]
    rows = await _place("knps_visitor_centers", _csv(headers, [row, row]))
    assert [record.tel for record in rows] == [None, None]


async def test_warn_mode_logs_and_keeps_the_old_none_behaviour(
    caplog: pytest.LogCaptureFixture,
) -> None:
    headers = [
        "연락처(TEL_NO)" if h == "전화번호(TELNO)" else h for h in _headers("knps_campgrounds")
    ]
    with caplog.at_level(logging.WARNING, logger="knps"):
        rows = await _place("knps_campgrounds", _csv(headers, [_point_row(headers)]), "warn")
    assert rows[0].tel is None
    assert "knps_campgrounds schema drift" in caplog.text
    assert "TEL_NO" in caplog.text


async def test_html_error_page_is_schema_drift_not_an_anonymous_row() -> None:
    page = "<!DOCTYPE html>\n<html><body>점검 중</body></html>\n".encode()
    with pytest.raises(KnpsSchemaDriftError) as caught:
        await _place("knps_visitor_centers", page)
    assert {"source_id", "name", "longitude", "latitude"} <= set(caught.value.missing_fields)


async def test_header_only_file_is_empty_not_success() -> None:
    payload = _csv(_headers("knps_visitor_centers"), [])
    with pytest.raises(KnpsParseError) as caught:
        await _place("knps_visitor_centers", payload)
    assert caught.value.failure_kind == "empty"


async def test_undeclared_dataset_is_not_checked() -> None:
    # 통계 dataset은 place record 형식을 선언하지 않는다 — 기존 동작(행 hash id) 그대로.
    rows = await _place("knps_visitor_statistics", _csv(["순번", "일자"], [["1", "2026-01-01"]]))
    assert rows[0].source_id.startswith("row:")


async def test_trails_without_course_id_header_is_drift_not_zero_courses() -> None:
    headers = [h if h != "국립공원관리번호" else "탐방로관리번호" for h in _headers("knps_trails")]
    rows = [_point_row(headers), _point_row(headers)]
    with pytest.raises(KnpsSchemaDriftError) as caught:
        await _geo("knps_trails", _csv(headers, rows))
    assert set(caught.value.missing_fields) == {"source_id"}
    assert "탐방로관리번호" in caught.value.unmapped_keys


async def test_trails_live_headers_assemble_a_course() -> None:
    headers = _headers("knps_trails")
    records = await _geo("knps_trails", _csv(headers, [_point_row(headers)] * 2))
    assert len(records) == 1
    assert records[0].geom_wkt.startswith("LINESTRING")


def test_sparse_field_missing_only_in_some_rows_is_not_drift() -> None:
    schema = PLACE_RECORD_SCHEMAS["knps_visitor_centers"]
    full = _headers("knps_visitor_centers")
    partial = [h for h in full if "TELNO" not in h]
    check_schema_drift("knps_visitor_centers", [partial, full], schema)
    with pytest.raises(KnpsSchemaDriftError):
        check_schema_drift("knps_visitor_centers", [partial, partial], schema)


def test_no_rows_is_not_checked() -> None:
    check_schema_drift("knps_visitor_centers", [], PLACE_RECORD_SCHEMAS["knps_visitor_centers"])


def test_invalid_mode_is_rejected() -> None:
    with pytest.raises(ValueError, match="schema_drift"):
        KnpsClient(schema_drift="ignore")  # type: ignore[arg-type]


# --- 적대 리뷰 반영(2026-12-02) ---------------------------------------------


def test_every_declared_field_is_verified_from_a_live_file() -> None:
    from knps.place_shp import SHELTER_RECORD_SCHEMA

    tables = [
        *PLACE_RECORD_SCHEMAS.values(),
        *GEO_RECORD_SCHEMAS.values(),
        SHELTER_RECORD_SCHEMA,
    ]
    assert all(spec.verified for table in tables for spec in table.values())


def test_unverified_field_alone_only_warns(caplog: pytest.LogCaptureFixture) -> None:
    schema = {
        "name": live(("KOR_NM",), ()),
        "tel": unverified(("TELNO",), (), "명세"),
    }
    with caplog.at_level(logging.WARNING, logger="knps"):
        check_schema_drift("x", [["KOR_NM"]], schema, bare_codes=True)
    assert "tel<-['TELNO'][미검증]" in caplog.text
    with pytest.raises(KnpsSchemaDriftError) as caught:
        check_schema_drift("x", [["OTHER"]], schema, bare_codes=True)
    assert caught.value.unverified_fields == ("tel",)
    assert set(caught.value.missing_fields) == {"name", "tel"}


async def test_every_drift_is_logged_with_header_names_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    renamed = {"명칭_한글(KOR_NM)": "영문명(NAME_KO)"}
    headers = [renamed.get(h, h) for h in _headers("knps_visitor_centers")]
    with caplog.at_level(logging.WARNING, logger="knps"):
        with pytest.raises(KnpsSchemaDriftError):
            await _place("knps_visitor_centers", _csv(headers, [_point_row(headers)]))
    assert "knps_visitor_centers schema drift" in caplog.text
    assert "127.5" not in caplog.text


async def test_headerless_csv_does_not_leak_first_row_values() -> None:
    # header 행이 없으면 첫 데이터 행이 header 자리에 온다 — 그 값을 메시지에 싣지 않는다.
    payload = "20101030001,동학사탐방안내소,127.2325631,36.3569579\nA,B,1,2\n".encode()
    with pytest.raises(KnpsSchemaDriftError) as caught:
        await _place("knps_visitor_centers", payload)
    message = str(caught.value)
    assert "동학사" not in message and "127.2325631" not in message
    assert "header row looks like data" in message
    assert caught.value.unmapped_keys == ()


async def test_trails_with_blank_course_ids_fail_instead_of_zero_courses() -> None:
    headers = _headers("knps_trails")
    rows = []
    for serial in range(3):
        values = zip(headers, _point_row(headers), strict=True)
        rows.append(
            [
                "" if h == "국립공원관리번호" else str(serial) if h == "일련번호" else v
                for h, v in values
            ]
        )
    with pytest.raises(KnpsParseError) as caught:
        await _geo("knps_trails", _csv(headers, rows))
    assert caught.value.failure_kind == "empty"
    assert "3 vertex rows" in str(caught.value)


async def test_geosite_invalid_latitude_and_missing_serial() -> None:
    rows = [
        ["196", "백령·대청", "국가", "분바위와 월띠", "124.7661", "124.7663", "옹진군", "59164"],
        [" ", "화성", "국가", "우음도", "37.2841", "126.7349", "경기", "110163"],
    ]
    for row in rows:
        row.append("POINT (127 38)")
    data = _csv([*_headers("geosites"), "WKT"], rows)
    bad, good = await _place("geosites", data)
    assert bad.source_id == "196" and bad.latitude is bad.longitude is None
    assert bad.raw["위도"] == "124.7661" and good.source_id.startswith("row:")
    geo, = await _geo("geosites", data)
    assert geo.name == good.name == "우음도"
    assert geo.source_id == good.source_id
    assert (geo.longitude, geo.latitude) == (126.7349, 37.2841)


@pytest.mark.parametrize(("lat", "lon"), [("0", "0"), ("37", "120"), ("31", "127")])
async def test_geosite_suspect_coordinates(lat, lon):
    data = _csv(_headers("geosites"), [["9", "공원", "국가", "명소", lat, lon, "", ""]])
    place, = await _place("geosites", data)
    assert place.latitude is place.longitude is None
    assert (place.raw["위도"], place.raw["경도"]) == (lat, lon)
    assert not await _geo("geosites", data)
