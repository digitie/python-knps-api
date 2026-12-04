"""탐방로 vertex 조립 회귀 — 뭉개진 관리번호·끊겨 온 vertex 조각.

2026-12-04 실측(원천 ``FILE_000000002823639``, 910,110행): 4자리 공원사무소(1001~2101) 행의
``국립공원관리번호``가 유효숫자 두 자리로 뭉개져(``10015010001`` → ``10000000000``) 13개 사무소
1,277구간이 12개 값으로 겹쳤다. 종전 조립은 같은 값의 vertex를 모두 이어 공원 전체를 훑는 단일
선(44~383 km, 원천 거리 0.4~12 km)을 만들었다.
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
from knps.exceptions import KnpsSchemaDriftError
from knps.files import SEGMENT_KEY_SOURCE_ID_PREFIX, SOURCE_ID_RULE_RAW_KEY, _order_runs

_LIVE = json.loads(
    (Path(__file__).parent / "data" / "knps_live_headers_2026-12-02.json").read_text("utf-8")
)
HEADERS: list[str] = [str(h) for h in _LIVE["knps_trails"]["headers"]]


def _row(
    *,
    management_no: str,
    office: str,
    serial: str,
    lon: float,
    lat: float,
    name: str = "코스",
    class_code: str = "501",
) -> list[str]:
    values = {
        "국립공원관리번호": management_no,
        "공원사무소코드": office,
        "분류코드": class_code,
        "일련번호": serial,
        "탐방코스(한글)": name,
        "경도": f"{lon:.7f}",
        "위도": f"{lat:.7f}",
    }
    return [values.get(header, "1") for header in HEADERS]


def _csv(rows: list[list[str]], headers: list[str] = HEADERS) -> bytes:
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(headers)
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8")


async def _trails(payload: bytes):
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as session:
        async with KnpsClient(session=session, max_rps=None) as client:  # type: ignore[arg-type]
            return await client.files.read_geo_records("knps_trails")


def _line(lon0: float, lat0: float, count: int, step: float = 0.001) -> list[tuple[float, float]]:
    return [(lon0 + step * i, lat0) for i in range(count)]


async def test_collided_management_numbers_are_regrouped_by_segment_key(caplog) -> None:
    rows = []
    # 사무소 1001의 두 구간이 같은 뭉개진 관리번호를 쓴다 — 서로 멀리 떨어져 있다.
    rows += [_row(management_no="10000000000", office="1001", serial="1", lon=x, lat=y)
             for x, y in _line(129.0, 36.4, 3)]
    rows += [_row(management_no="10000000000", office="1001", serial="2", lon=x, lat=y)
             for x, y in _line(129.2, 36.5, 4)]
    # 정상 3자리 사무소 구간은 관리번호를 그대로 쓴다.
    rows += [_row(management_no="20105010001", office="201", serial="1", lon=x, lat=y)
             for x, y in _line(127.28, 36.33, 2)]
    with caplog.at_level(logging.WARNING, logger="knps"):
        records = await _trails(_csv(rows))

    by_id = {record.source_id: record for record in records}
    assert set(by_id) == {
        f"{SEGMENT_KEY_SOURCE_ID_PREFIX}1001:501:1",
        f"{SEGMENT_KEY_SOURCE_ID_PREFIX}1001:501:2",
        "20105010001",
    }
    first = by_id[f"{SEGMENT_KEY_SOURCE_ID_PREFIX}1001:501:1"]
    assert first.geom_wkt.count(",") == 2  # 3 vertex, 다른 구간 vertex가 섞이지 않는다
    assert first.raw[SOURCE_ID_RULE_RAW_KEY] == "segment_key"
    assert first.raw["국립공원관리번호"] == "10000000000"  # 원천 값은 그대로 보존
    assert by_id[f"{SEGMENT_KEY_SOURCE_ID_PREFIX}1001:501:2"].geom_wkt.count(",") == 3
    assert SOURCE_ID_RULE_RAW_KEY not in by_id["20105010001"].raw
    assert "regrouped by segment key" in caplog.text


async def test_collided_rows_without_segment_key_are_dropped_not_merged(caplog) -> None:
    rows = [_row(management_no="12000000000", office="1201", serial="1", lon=x, lat=y)
            for x, y in _line(128.5, 37.0, 2)]
    rows += [_row(management_no="12000000000", office="1202", serial="1", lon=x, lat=y)
             for x, y in _line(128.0, 36.9, 2)]
    rows.append(_row(management_no="12000000000", office="1202", serial="", lon=130.0, lat=38.0))
    with caplog.at_level(logging.WARNING, logger="knps"):
        records = await _trails(_csv(rows))
    assert sorted(record.source_id for record in records) == [
        f"{SEGMENT_KEY_SOURCE_ID_PREFIX}1201:501:1",
        f"{SEGMENT_KEY_SOURCE_ID_PREFIX}1202:501:1",
    ]
    assert all("130.0" not in record.geom_wkt for record in records)
    assert "dropped 1 unattributable" in caplog.text


async def test_unique_management_number_keeps_source_id_even_across_split_runs() -> None:
    # 한 구간의 vertex가 다른 구간 행 사이로 끊겨 와도(파일 순서로 이어짐) id·순서가 그대로다.
    a = _line(127.0, 35.0, 4)
    rows = [_row(management_no="20105010007", office="201", serial="7", lon=x, lat=y)
            for x, y in a[:2]]
    rows += [_row(management_no="20105010008", office="201", serial="8", lon=x, lat=y)
             for x, y in _line(127.5, 35.5, 2)]
    rows += [_row(management_no="20105010007", office="201", serial="7", lon=x, lat=y)
             for x, y in a[2:]]
    records = await _trails(_csv(rows))
    seven = next(record for record in records if record.source_id == "20105010007")
    assert seven.geom_wkt == "LINESTRING (127 35, 127.001 35, 127.002 35, 127.003 35)"


def _s(points: list[tuple[float, float]]) -> list[tuple[str, str]]:
    return [(f"{x:.4f}", f"{y:.4f}") for x, y in points]


def test_order_runs_keeps_file_order_when_already_continuous() -> None:
    line = _line(127.0, 35.0, 6)
    runs = [_s(line[:3]), _s(line[2:])]
    assert _order_runs(runs) == _s(line[:3]) + _s(line[2:])


def test_order_runs_swaps_out_of_order_runs_without_reversing() -> None:
    line = _line(127.0, 35.0, 6)
    runs = [_s(line[3:]), _s(line[:3])]  # 뒤 조각이 먼저 왔다
    assert _order_runs(runs) == _s(line[:3]) + _s(line[3:])


def test_order_runs_reverses_a_backwards_middle_run() -> None:
    line = _line(127.0, 35.0, 9)
    runs = [_s(line[:3]), _s(list(reversed(line[3:6]))), _s(line[6:])]
    assert _order_runs(runs) == _s(line)


def test_order_runs_leaves_many_runs_in_file_order() -> None:
    line = _line(127.0, 35.0, 10)
    runs = [_s(line[i : i + 2]) for i in range(8, -1, -2)]  # 5조각, 역순
    assert _order_runs(runs) == [point for run in runs for point in run]


@pytest.mark.parametrize("header", ["공원사무소코드", "분류코드", "일련번호"])
async def test_missing_segment_key_header_is_schema_drift(header: str) -> None:
    headers = [h if h != header else f"{header}_변경" for h in HEADERS]
    rows = [_row(management_no="20105010001", office="201", serial="1", lon=x, lat=y)
            for x, y in _line(127.0, 35.0, 2)]
    with pytest.raises(KnpsSchemaDriftError) as caught:
        await _trails(_csv(rows, headers))
    assert len(caught.value.missing_fields) == 1
