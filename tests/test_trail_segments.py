"""탐방로 vertex 조립 회귀 — 구간 자연키 id·끊겨 온 vertex 조각.

2026-12-04 실측(원천 ``FILE_000000002823639``, 910,110행): 4자리 공원사무소(1001~2101) 행의
``국립공원관리번호``가 유효숫자 두 자리로 뭉개져(``10015010001`` → ``10000000000``) 13개 사무소
1,277구간이 12개 값으로 겹쳤다. 종전 조립은 같은 값의 vertex를 모두 이어 공원 전체를 훑는 단일
선(44~4,481 km, 원천 거리 0.4~19 km)을 만들었다. 이제 모든 구간을 자연키 ``seg:…``로 묶는다.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import random
from pathlib import Path

import httpx
import pytest

from knps import KnpsClient
from knps.exceptions import KnpsSchemaDriftError
from knps.files import (
    SEGMENT_KEY_SOURCE_ID_PREFIX,
    SOURCE_ID_RULE_RAW_KEY,
    _normalize_key_part,
    _order_runs,
)

_LIVE = json.loads(
    (Path(__file__).parent / "data" / "knps_live_headers_2026-12-02.json").read_text("utf-8")
)
HEADERS: list[str] = [str(h) for h in _LIVE["knps_trails"]["headers"]]
SEG = SEGMENT_KEY_SOURCE_ID_PREFIX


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


def _segment(number: str, office: str, serial: str, points, **kw) -> list[list[str]]:
    return [
        _row(management_no=number, office=office, serial=serial, lon=x, lat=y, **kw)
        for x, y in points
    ]


def _real_shaped_rows() -> list[list[str]]:
    """실제 원천 모양: 뭉개진 관리번호 두 구간, 정상 관리번호 한 구간, 조각 안 도약 한 구간."""
    rows = []
    rows += _segment("10000000000", "1001", "1", _line(129.0, 36.4, 3))
    rows += _segment("10000000000", "1001", "2", _line(129.2, 36.5, 4))
    rows += _segment("20105010001", "201", "1", _line(127.28, 36.33, 2))
    # 조각 안 도약(원천 디지타이징 결함) — 고치지 않고 그대로 낸다.
    jump = [(128.0, 35.0), (128.001, 35.0), (128.05, 35.0), (128.051, 35.0)]
    rows += _segment("16000000000", "1601", "30", jump)
    return rows


async def test_every_segment_uses_the_natural_key_id() -> None:
    records = await _trails(_csv(_real_shaped_rows()))
    by_id = {record.source_id: record for record in records}
    assert set(by_id) == {f"{SEG}1001:501:1", f"{SEG}1001:501:2", f"{SEG}201:501:1",
                          f"{SEG}1601:501:30"}
    first = by_id[f"{SEG}1001:501:1"]
    assert first.geom_wkt.count(",") == 2  # 3 vertex, 다른 구간 vertex가 섞이지 않는다
    assert first.raw[SOURCE_ID_RULE_RAW_KEY] == "segment_key"
    assert first.raw["국립공원관리번호"] == "10000000000"  # 원천 값은 그대로 보존
    assert by_id[f"{SEG}201:501:1"].raw["국립공원관리번호"] == "20105010001"
    assert by_id[f"{SEG}1001:501:2"].geom_wkt.count(",") == 3
    # 조각 안 도약은 알려진 한계 — 한 선으로 그대로 나온다.
    assert by_id[f"{SEG}1601:501:30"].geom_wkt.count(",") == 3


async def test_ids_are_independent_of_row_order_and_typo_rows() -> None:
    rows = _real_shaped_rows()
    baseline = {r.source_id: r.geom_wkt for r in await _trails(_csv(rows))}

    # 구간을 통째로 섞어도(같은 구간 vertex 순서는 유지) id·선이 같다.
    groups: dict[tuple[str, str], list[list[str]]] = {}
    office_i, serial_i = HEADERS.index("공원사무소코드"), HEADERS.index("일련번호")
    for row in rows:
        groups.setdefault((row[office_i], row[serial_i]), []).append(row)
    keys = list(groups)
    random.Random(7).shuffle(keys)
    shuffled = [row for key in keys for row in groups[key]]
    assert {r.source_id: r.geom_wkt for r in await _trails(_csv(shuffled))} == baseline

    # 관리번호 오타 행 하나가 끼어도 id는 자연키라 같다.
    number_i = HEADERS.index("국립공원관리번호")
    typo = [list(row) for row in rows]
    typo[1][number_i] = "99999999999"
    assert {r.source_id: r.geom_wkt for r in await _trails(_csv(typo))} == baseline


async def test_leading_zero_and_float_serials_are_the_same_segment() -> None:
    rows = _segment("20105010001", "201", "0001", _line(127.0, 35.0, 2))
    rows += _segment("20105010001", "201", "1.0", _line(127.002, 35.0, 2))
    (record,) = await _trails(_csv(rows))
    assert record.source_id == f"{SEG}201:501:1"
    assert record.geom_wkt.count(",") == 3


def test_normalize_key_part() -> None:
    assert _normalize_key_part(" 0001 ") == "1"
    assert _normalize_key_part("1.0") == "1"
    assert _normalize_key_part("1.5") == "1.5"
    assert _normalize_key_part("A01") == "A01"


async def test_rows_without_segment_key_are_dropped_not_merged(caplog) -> None:
    rows = _segment("12000000000", "1201", "1", _line(128.5, 37.0, 2))
    rows += _segment("12000000000", "1202", "1", _line(128.0, 36.9, 2))
    rows.append(_row(management_no="12000000000", office="1202", serial="", lon=130.0, lat=38.0))
    with caplog.at_level(logging.WARNING, logger="knps"):
        records = await _trails(_csv(rows))
    assert sorted(record.source_id for record in records) == [
        f"{SEG}1201:501:1",
        f"{SEG}1202:501:1",
    ]
    assert all("130" not in record.geom_wkt for record in records)
    assert "dropped 1 vertex rows" in caplog.text


async def test_split_runs_keep_file_order_and_representative_point_is_line_start() -> None:
    a = _line(127.0, 35.0, 4)
    rows = _segment("20105010007", "201", "7", a[:2])
    rows += _segment("20105010008", "201", "8", _line(127.5, 35.5, 2))
    rows += _segment("20105010007", "201", "7", a[2:])
    records = await _trails(_csv(rows))
    seven = next(record for record in records if record.source_id == f"{SEG}201:501:7")
    assert seven.geom_wkt == "LINESTRING (127 35, 127.001 35, 127.002 35, 127.003 35)"
    assert (seven.longitude, seven.latitude) == (127.0, 35.0)


async def test_reordered_runs_move_the_representative_point_and_large_bridges_warn(
    caplog,
) -> None:
    line = _line(127.0, 35.0, 6)
    far = _line(127.1, 35.0, 2)  # 약 9 km 떨어진 조각
    rows = _segment("20105010009", "201", "9", line[3:])
    rows += _segment("20105010010", "201", "10", _line(127.5, 35.5, 2))
    rows += _segment("20105010009", "201", "9", line[:3])
    rows += _segment("20105010010", "201", "10", _line(127.6, 35.5, 2))
    rows += _segment("20105010009", "201", "9", far)
    with caplog.at_level(logging.WARNING, logger="knps"):
        records = await _trails(_csv(rows))
    nine = next(record for record in records if record.source_id == f"{SEG}201:501:9")
    assert nine.geom_wkt.startswith("LINESTRING (127 35, 127.001 35, 127.002 35, 127.003 35")
    assert (nine.longitude, nine.latitude) == (127.0, 35.0)
    assert "bridged a gap over 500 m" in caplog.text
    assert f"{SEG}201:501:9=" in caplog.text


def _s(points: list[tuple[float, float]]) -> list[tuple[str, str]]:
    return [(f"{x:.4f}", f"{y:.4f}") for x, y in points]


def test_order_runs_keeps_file_order_when_already_continuous() -> None:
    line = _line(127.0, 35.0, 6)
    points, gap = _order_runs([_s(line[:3]), _s(line[2:])])
    assert points == _s(line[:3]) + _s(line[2:])
    assert gap == 0.0


def test_order_runs_swaps_out_of_order_runs_without_reversing() -> None:
    line = _line(127.0, 35.0, 6)
    points, _gap = _order_runs([_s(line[3:]), _s(line[:3])])
    assert points == _s(line[:3]) + _s(line[3:])


def test_order_runs_reverses_a_backwards_middle_run() -> None:
    line = _line(127.0, 35.0, 9)
    runs = [_s(line[:3]), _s(list(reversed(line[3:6]))), _s(line[6:])]
    assert _order_runs(runs)[0] == _s(line)


def test_order_runs_chains_many_runs_greedily_by_nearest_endpoint() -> None:
    line = _line(127.0, 35.0, 12)
    pieces = [_s(line[i : i + 2]) for i in range(0, 12, 2)]  # 6조각
    runs = [pieces[0], pieces[3], pieces[5], pieces[1], pieces[4], pieces[2]]
    points, gap = _order_runs(runs)
    assert points == _s(line)
    assert gap < 200


@pytest.mark.parametrize("header", ["공원사무소코드", "분류코드", "일련번호"])
async def test_missing_segment_key_header_is_schema_drift(header: str) -> None:
    headers = [h if h != header else f"{header}_변경" for h in HEADERS]
    rows = _segment("20105010001", "201", "1", _line(127.0, 35.0, 2))
    with pytest.raises(KnpsSchemaDriftError) as caught:
        await _trails(_csv(rows, headers))
    assert len(caught.value.missing_fields) == 1
