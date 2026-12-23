"""공간 CSV를 한 행씩 읽는다. 읽는 방법만 바뀌고 feature와 오류는 ``extract_geometries``와 같다."""

from __future__ import annotations

import io
import tracemalloc
import zipfile

import httpx
import pytest

from knps import KnpsClient, KnpsParseError, file_dataset
from knps.geometry import extract_geometries, open_features

HEADER = (
    "공원사무소코드,분류코드,일련번호,국립공원관리번호,"
    "탐방코스(한글),탐방코스(영문),경도,위도,비고\n"
)


def _rows(count: int, *, segments: int = 5, note: str = "") -> str:
    return "".join(
        f"1001,501,{index % segments},1,코스,course,{127 + index / 1e6:.6f},37.1,{note}\n"
        for index in range(count)
    )


@pytest.mark.parametrize("zipped", [False, True])
@pytest.mark.parametrize("max_features", [None, 0, 2, -1])
def test_open_features_yields_the_same_features(zipped: bool, max_features: int | None) -> None:
    text = HEADER + _rows(3) + "\n1001,501\n" + _rows(1, note='"가\r\n나"')
    data = text.encode("cp949")
    if zipped:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("trails.csv", data)
        data = buffer.getvalue()
    dataset = file_dataset("knps_trails")

    source = open_features(dataset, data, max_features=max_features)
    expected = extract_geometries(dataset, data, max_features=max_features).features

    assert source.rows == len(expected)
    assert [list(keys) for keys in source.header_sets] == [list(f.as_dict) for f in expected]
    assert tuple(source.features) == expected


def test_a_broken_last_row_fails_before_any_feature() -> None:
    data = (HEADER + _rows(3) + _rows(1, note="가" * 140_000)).encode()

    with pytest.raises(KnpsParseError, match="failed to parse CSV"):
        open_features(file_dataset("knps_trails"), data)


async def test_reading_trails_does_not_hold_every_row() -> None:
    count = 20_000
    # 실제 파일처럼 한 구간의 행이 이어져 있다.
    data = (HEADER + "".join(_rows(count // 5, segments=1).replace("501,0,", f"501,{n},")
                             for n in range(5))).encode()

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=data)

    async with KnpsClient(http_transport=httpx.MockTransport(respond), max_rps=None) as client:
        tracemalloc.start()
        try:
            records = await client.files.read_geo_records("knps_trails")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    assert [record.source_id for record in records] == [f"seg:1001:501:{n}" for n in range(5)]
    # 행마다 객체를 남기면 행당 수 KB가 든다. 좌표만 남기면 수백 byte다.
    assert peak / count < 1_000
