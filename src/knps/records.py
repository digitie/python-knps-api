"""KNPS 파일 dataset을 typed·정규화 record로 변환하는 normalizer.

KNPS CSV header는 기관/연식에 따라 형식이 제각각이다(:mod:`knps.records` docstring
하단 "관찰된 header 변종" 참고). 이 모듈은 header→value 매핑을 받아서

- ``(CODE)`` 접미사에 임베디드된 영문 코드를 우선 추출하고,
- 코드가 없으면 순한글 header 이름으로 fallback

하여 공통 필드(:class:`KnpsPlaceRecord` / :class:`KnpsGeoRecord`)로 정규화한다.
header best-guess의 1차 책임을 provider 라이브러리(이 곳)가 지도록 해서,
downstream(``python-krtour-map`` 등)이 raw header를 추측하지 않게 한다.

관찰된 header 변종 (2026-06-07 live 다운로드 확인):

- 표준 point (visitor_centers/restrooms/campgrounds/cultural_resources):
  ``관리번호(OBJECTID)`` · ``국립공원관리번호(ID_CD)`` · ``일련번호(SEQNO)`` ·
  ``명칭_한글(KOR_NM)`` · ``명칭_영어(ENG_NM)`` · ``주소_지번(LNM_ADRES)`` ·
  ``주소_새주소(RDNMADR)`` · ``전화번호(TELNO)`` · ``고도(ELEVATION)`` ·
  ``경도(LONGITUDE)`` · ``위도(LATITUDE)``.
- weather_stations: ``번호(NO)`` · ``소속위치(STN_NAME)`` · ``아이디(STN_ID)`` ·
  ``위도(LAT)`` · ``경도(LON)`` · ``높이(HT)`` · ``주소(ADDRESS)``.
- trails: 대부분 순한글, 코드 없음 — ``국립공원관리번호`` · ``탐방코스(한글)`` ·
  ``탐방코스(영문)`` · ``경도`` · ``위도`` · ``난이도`` …
  (``(한글)``/``(영문)`` 괄호는 영문 코드가 아니므로 코드 추출에서 제외된다.)
- hazard_zones: 순한글 — ``고유번호`` · ``GIS위치``(POINT WKT) · ``국립공원명`` ·
  ``명칭`` …
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from .exceptions import KnpsSchemaDriftError
from .models import Geometry, KnpsGeoRecord, KnpsPlaceRecord

# header 끝의 ``(영문코드)`` 접미사. 첫 글자는 ASCII 영문이어야 해서
# ``(한글)``/``(영문)`` 같은 순한글 괄호는 코드로 오인하지 않는다.
_BARE_CODE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_CODE_SUFFIX = re.compile(r"\(([A-Za-z][A-Za-z0-9_ ]*)\)\s*$")

# 필드별 후보. 코드(대문자, 대소문자 무시 매칭) 우선 → 순한글 header fallback.
# live 데이터로 확정한 우선순위다. source_id는 가장 안정적인 전역 식별자를
# 선호한다: ID_CD(국립공원관리번호)는 전국 단위 안정 id라 OBJECTID/SEQNO(파일
# 로컬 일련번호)보다 우선한다.
_SOURCE_ID_CODES = ("ID_CD", "STN_ID", "OBJECTID", "SEQNO", "NO")
_SOURCE_ID_KOREAN = ("국립공원관리번호", "고유번호")

_NAME_CODES = ("KOR_NM", "STN_NAME")
_NAME_KOREAN = ("명칭_한글", "탐방코스(한글)", "소속위치", "명칭", "국립공원명")

_NAME_EN_CODES = ("ENG_NM",)
_NAME_EN_KOREAN = ("탐방코스(영문)", "명칭_영어")

_LONGITUDE_CODES = ("LONGITUDE", "LON")
_LONGITUDE_KOREAN = ("경도",)

_LATITUDE_CODES = ("LATITUDE", "LAT")
_LATITUDE_KOREAN = ("위도",)

_ROAD_ADDRESS_CODES = ("RDNMADR",)
_ROAD_ADDRESS_KOREAN = ("주소_새주소",)

_JIBUN_ADDRESS_CODES = ("LNM_ADRES", "ADDRESS")
_JIBUN_ADDRESS_KOREAN = ("주소_지번", "주소")

_TEL_CODES = ("TELNO",)
_TEL_KOREAN = ("전화번호",)

_ELEVATION_CODES = ("ELEVATION", "HT")
_ELEVATION_KOREAN = ("고도", "높이")


class HeaderIndex:
    """header→value 매핑을 코드/순한글 lookup용으로 색인한다."""

    __slots__ = ("by_code", "by_full", "by_base")

    def __init__(self, raw: Mapping[str, str | None], *, bare_codes: bool = False) -> None:
        # 코드(대문자) → value, 순한글 full header → value,
        # 코드 접미사를 떼어낸 base header → value.
        self.by_code: dict[str, str | None] = {}
        self.by_full: dict[str, str | None] = {}
        self.by_base: dict[str, str | None] = {}
        for header, value in raw.items():
            stripped = header.strip()
            self.by_full.setdefault(stripped, value)
            match = _CODE_SUFFIX.search(stripped)
            if match is not None:
                code = match.group(1).strip().upper()
                self.by_code.setdefault(code, value)
                base = stripped[: match.start()].strip()
                if base:
                    self.by_base.setdefault(base, value)
            else:
                if bare_codes and _BARE_CODE.fullmatch(stripped):
                    self.by_code.setdefault(stripped.upper(), value)
                self.by_base.setdefault(stripped, value)

    def has(self, codes: tuple[str, ...], korean: tuple[str, ...]) -> bool:
        """:meth:`lookup`이 볼 header가 **있는지**만 본다(값이 비었는지는 묻지 않는다)."""

        return any(code.upper() in self.by_code for code in codes) or any(
            name in self.by_full or name in self.by_base for name in korean
        )

    def lookup(self, codes: tuple[str, ...], korean: tuple[str, ...]) -> str | None:
        """코드 우선 → 순한글(full → base) 순으로 첫 비어있지 않은 값을 찾는다."""

        for code in codes:
            value = self.by_code.get(code.upper())
            if value is not None and value.strip() != "":
                return value
        for name in korean:
            for table in (self.by_full, self.by_base):
                value = table.get(name)
                if value is not None and value.strip() != "":
                    return value
        return None


# 이름 앞의 현행/구 표식(``現``·``舊``, 괄호형 ``(現)``·``（舊）`` 포함). 원천이 같은 시설의
# 이전 위치와 구분하려고 붙인 메모라 시설 이름이 아니다(python-knps-api#17 후속,
# 공식 대피소 ``現노고단대피소``). 원문은 ``raw``에 그대로 남는다. 괄호 없는 표식은 뒤에 한글이나
# 공백이 올 때만 표식이다 — ``現代…``·``舊基里…`` 같은 한자어 이름을 자르지 않는다.
_STATUS_MARKER = re.compile(r"^\s*(?:[現舊](?=[\s가-힣])|[(（]\s*[現舊]\s*[)）])\s*")


def _strip_status_marker(name: str | None) -> str | None:
    """이름 맨 앞의 ``現``/``舊`` 표식만 걷는다. 걷고 나서 비면 원문을 유지한다."""

    if name is None:
        return None
    match = _STATUS_MARKER.match(name)
    if match is None:
        return name
    rest = name[match.end() :]
    return rest if rest.strip() else name


def _maybe_float(value: str | None) -> float | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = float(text)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def _synth_source_id(raw: Mapping[str, str | None]) -> str:
    """실제 식별자가 없을 때 행 내용으로 결정적 fallback id를 만든다."""

    payload = "".join(
        f"{key}{'' if value is None else value}"
        for key, value in sorted(raw.items())
    )
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()
    return f"row:{digest[:16]}"


# 한국보호지역(WDPA 형식 SHP, ``knps_protected_areas``)의 전역 식별자. 영문 bare header라
# ``HeaderIndex``의 코드 색인이 아니라 header 이름 그대로 찾는다. ``WDPA_PID``(구획 id)가
# ``WDPAID``(보호지역 id)보다 세밀하므로 먼저 본다. DBF 숫자 필드라 ``555571373.0``처럼
# 오므로 정수 꼴의 ``.0``만 걷는다.
_WDPA_DATASET_KEY = "knps_protected_areas"
_WDPA_ID_HEADERS = ("WDPA_PID", "WDPAID")
_WDPA_NAME_HEADERS = ("ORIG_NAME", "NAME")
_WDPA_NAME_EN_HEADERS = ("NAME",)
_INTEGRAL_FLOAT = re.compile(r"^(\d+)\.0+$")

# 국립공원 공원경계 SHP(``knps_park_boundaries``)의 공원 코드·공원명 bare header. 공용
# normalizer의 후보에 섞지 않는다 — 공원코드는 공원 안 시설마다 같으므로, 다른 dataset에 이
# 열이 생기면 행들이 한 id로 합쳐진다(대피소·탐방로 vertex 조립).
_PARK_BOUNDARY_DATASET_KEY = "knps_park_boundaries"
_PARK_BOUNDARY_ID_HEADERS = ("NPK_CD",)
_PARK_BOUNDARY_NAME_HEADERS = ("NPK_NM",)


def _is_wdpa(dataset_key: str | None, index: HeaderIndex) -> bool:
    return dataset_key == _WDPA_DATASET_KEY and any(
        header in index.by_full for header in _WDPA_ID_HEADERS
    )


def _wdpa_source_id(index: HeaderIndex) -> str | None:
    resolved = index.lookup((), _WDPA_ID_HEADERS)
    if resolved is None or not resolved.strip():
        return None
    text = resolved.strip()
    match = _INTEGRAL_FLOAT.fullmatch(text)
    return match.group(1) if match is not None else text


def _resolve_source_id(
    index: HeaderIndex,
    raw: Mapping[str, str | None],
    *,
    dataset_key: str | None = None,
) -> str:
    if _is_wdpa(dataset_key, index):
        wdpa_id = _wdpa_source_id(index)
        if wdpa_id is not None:
            return wdpa_id
    korean: tuple[str, ...] = _SOURCE_ID_KOREAN
    if dataset_key == _PARK_BOUNDARY_DATASET_KEY:
        korean = korean + _PARK_BOUNDARY_ID_HEADERS
    if dataset_key == "geosites":
        korean = ("연번",)
    resolved = index.lookup(_SOURCE_ID_CODES, korean)
    if resolved is not None and resolved.strip():
        return resolved.strip()
    return _synth_source_id(raw)


def valid_geosite_point(lon: float | None, lat: float | None) -> bool:
    """원본에 위도 124.7661이 있다. 좌표를 추측해 고치지 않는다."""
    return lon is not None and lat is not None and -180 <= lon <= 180 and -90 <= lat <= 90


def normalize_place_record(
    dataset_key: str,
    raw: Mapping[str, str | None],
    *,
    bare_codes: bool = False,
) -> KnpsPlaceRecord:
    """header→value 매핑을 :class:`KnpsPlaceRecord`로 정규화한다.

    bare_codes=True는 SHP DBF의 접미사 없는 영문 코드를 명시적으로 허용한다.
    기본 CSV 코드/순한글 경로는 그대로 유지한다.

    실제 식별자가 없는 행도 버리지 않고 행 내용 해시(``row:...``)를
    ``source_id``로 채워서 보존한다.
    """

    index = HeaderIndex(raw, bare_codes=bare_codes)
    longitude = _maybe_float(index.lookup(_LONGITUDE_CODES, _LONGITUDE_KOREAN))
    latitude = _maybe_float(index.lookup(_LATITUDE_CODES, _LATITUDE_KOREAN))
    name = index.lookup(_NAME_CODES, _NAME_KOREAN)
    if dataset_key == "geosites":
        name = index.lookup((), ("지질명소명",))
        if not valid_geosite_point(longitude, latitude):
            longitude = latitude = None
    return KnpsPlaceRecord(
        dataset_key=dataset_key,
        source_id=_resolve_source_id(index, raw, dataset_key=dataset_key),
        name=_strip_status_marker(name),
        name_en=index.lookup(_NAME_EN_CODES, _NAME_EN_KOREAN),
        longitude=longitude,
        latitude=latitude,
        road_address=index.lookup(_ROAD_ADDRESS_CODES, _ROAD_ADDRESS_KOREAN),
        jibun_address=index.lookup(_JIBUN_ADDRESS_CODES, _JIBUN_ADDRESS_KOREAN),
        tel=index.lookup(_TEL_CODES, _TEL_KOREAN),
        elevation=_maybe_float(index.lookup(_ELEVATION_CODES, _ELEVATION_KOREAN)),
        raw=dict(raw),
    )


def normalize_geo_record(
    dataset_key: str,
    geom_wkt: str,
    raw: Mapping[str, str | None],
    *,
    centroid: tuple[float | None, float | None] | None = None,
) -> KnpsGeoRecord:
    """geometry WKT와 header→value 매핑을 :class:`KnpsGeoRecord`로 정규화한다.

    ``centroid``(대표점 lon/lat)가 주어지면 그것을 좌표로 쓰고, 없으면 속성에서
    경도/위도를 정규화해 채운다.
    """

    index = HeaderIndex(raw)
    if centroid is not None and centroid[0] is not None and centroid[1] is not None:
        longitude, latitude = centroid
    else:
        longitude = _maybe_float(index.lookup(_LONGITUDE_CODES, _LONGITUDE_KOREAN))
        latitude = _maybe_float(index.lookup(_LATITUDE_CODES, _LATITUDE_KOREAN))
    if _is_wdpa(dataset_key, index):
        name = index.lookup((), _WDPA_NAME_HEADERS)
        name_en = index.lookup((), _WDPA_NAME_EN_HEADERS)
    elif dataset_key == "geosites":
        name = index.lookup((), ("지질명소명",))
        name_en = None
    elif dataset_key == _PARK_BOUNDARY_DATASET_KEY:
        name = index.lookup(_NAME_CODES, _NAME_KOREAN + _PARK_BOUNDARY_NAME_HEADERS)
        name_en = index.lookup(_NAME_EN_CODES, _NAME_EN_KOREAN)
    else:
        name = index.lookup(_NAME_CODES, _NAME_KOREAN)
        name_en = index.lookup(_NAME_EN_CODES, _NAME_EN_KOREAN)
    return KnpsGeoRecord(
        dataset_key=dataset_key,
        source_id=_resolve_source_id(index, raw, dataset_key=dataset_key),
        name=_strip_status_marker(name),
        name_en=name_en,
        geom_wkt=geom_wkt,
        longitude=longitude,
        latitude=latitude,
        road_address=index.lookup(_ROAD_ADDRESS_CODES, _ROAD_ADDRESS_KOREAN),
        raw=dict(raw),
    )


# ---------------------------------------------------------------------------
# 원천 형식 변경(schema drift) 감지
# ---------------------------------------------------------------------------
#
# 위 normalizer는 header가 없으면 조용히 None(또는 행 hash id)을 낸다. 원천이 header 이름을
# 바꾸면 오류 없이 모든 행의 필드가 비는 것이다(python-krex-api#22 휴게소 사고와 같은 부류).
# 그래서 dataset마다 "원천이 보내는 필드"를 아래 표로 선언하고, 파일(=응답 한 벌)의 header
# 집합에 그 필드의 별칭이 **하나도 없으면** 형식 변경으로 본다. 값이 빈 행은 정상이다.
# 표는 2026-12-02 live 다운로드의 실제 header로 맞췄다. 표에 없는 dataset·필드는 검사하지 않는다.

SchemaDriftMode = Literal["raise", "warn"]
SCHEMA_DRIFT_MODES: tuple[SchemaDriftMode, ...] = ("raise", "warn")

LIVE_2026_12_02 = "2026-12-02 live 다운로드 실측(tests/data/knps_live_headers_2026-12-02.json)"

_LOGGER = logging.getLogger("knps")
_MAX_UNMAPPED_KEYS = 10


@dataclass(frozen=True, slots=True)
class SourceField:
    """정규화가 읽는 원천 필드 하나: header 별칭과 그 근거.

    ``codes``·``names``는 :meth:`HeaderIndex.lookup` 인자 그대로(영문 코드 후보, 순한글/bare header
    후보)다. ``verified=True``는 실제 파일로 header가 온다는 것을 확인한 필드로, 사라지면 기본
    raise다. ``verified=False``(명세·추정만)는 사라져도 경고만 낸다 — 지금 표의 필드는 모두
    2026-12-02 실측이라 전부 ``verified=True``다. 미검증 필드를 검증으로 올리려면 실제 파일을 받아
    header 이름을 ``tests/data``에 남기고 표에서 :func:`live`로 바꾼다.
    """

    codes: tuple[str, ...]
    names: tuple[str, ...]
    verified: bool
    source: str

    @property
    def aliases(self) -> tuple[str, ...]:
        return self.codes + self.names


FieldAliases = SourceField
"""호환 이름 — 표의 값은 :class:`SourceField`다."""


def live(codes: tuple[str, ...], names: tuple[str, ...]) -> SourceField:
    """실측 파일로 확인한 필드."""

    return SourceField(codes, names, True, LIVE_2026_12_02)


def unverified(codes: tuple[str, ...], names: tuple[str, ...], source: str) -> SourceField:
    """명세·추정으로만 아는 필드(사라져도 경고만)."""

    return SourceField(codes, names, False, source)


_PLACE_FIELD_ALIASES: dict[str, SourceField] = {
    "source_id": live(_SOURCE_ID_CODES, _SOURCE_ID_KOREAN),
    "name": live(_NAME_CODES, _NAME_KOREAN),
    "name_en": live(_NAME_EN_CODES, _NAME_EN_KOREAN),
    "longitude": live(_LONGITUDE_CODES, _LONGITUDE_KOREAN),
    "latitude": live(_LATITUDE_CODES, _LATITUDE_KOREAN),
    "road_address": live(_ROAD_ADDRESS_CODES, _ROAD_ADDRESS_KOREAN),
    "jibun_address": live(_JIBUN_ADDRESS_CODES, _JIBUN_ADDRESS_KOREAN),
    "tel": live(_TEL_CODES, _TEL_KOREAN),
    "elevation": live(_ELEVATION_CODES, _ELEVATION_KOREAN),
}


def _pick(*fields: str) -> dict[str, SourceField]:
    return {field: _PLACE_FIELD_ALIASES[field] for field in fields}


_STANDARD_POINT = ("source_id", "name", "name_en", "longitude", "latitude")
_STANDARD_ADDRESS = ("road_address", "jibun_address", "elevation")

PLACE_RECORD_SCHEMAS: dict[str, dict[str, SourceField]] = {
    "geosites": {
        "source_id": live((), ("연번",)),
        "name": live((), ("지질명소명",)),
        **_pick("longitude", "latitude"),
    },
    "knps_visitor_centers": _pick(*_STANDARD_POINT, *_STANDARD_ADDRESS, "tel"),
    "knps_campgrounds": _pick(*_STANDARD_POINT, *_STANDARD_ADDRESS, "tel"),
    # 화장실·문화자원 원천에는 전화번호 열이 처음부터 없다(2014 표준 point 중 이 둘만).
    "knps_restrooms": _pick(*_STANDARD_POINT, *_STANDARD_ADDRESS),
    "knps_cultural_resources": _pick(*_STANDARD_POINT, *_STANDARD_ADDRESS),
    # 기상관측장비는 영문명·도로명·전화번호 열이 없고 주소 하나(ADDRESS→지번)만 있다.
    "knps_weather_stations": _pick(
        "source_id", "name", "longitude", "latitude", "jibun_address", "elevation"
    ),
}
"""``read_place_records``(CSV 경로)가 원천에서 받는다고 선언한 필드. 대피소 SHP는
:mod:`knps.place_shp`가 따로 선언한다."""

# geo 경로의 경위도는 geometry 대표점이다 — 경도/위도 열이 사라지면 geometry 추출이 이미
# 실패하므로 여기서는 이름·id만 본다. geo 경로는 bare 영문 코드를 켜지 않는다(HeaderIndex 기본).
GEO_RECORD_SCHEMAS: dict[str, dict[str, SourceField]] = {
    "geosites": PLACE_RECORD_SCHEMAS["geosites"],
    # 탐방로는 국립공원관리번호로 vertex 행을 코스로 묶는다 — 이 열이 사라지면 모든 코스가
    # vertex 1개짜리가 되어 **0건**을 성공으로 돌려준다.
    # 구간 자연키 세 열(공원사무소·분류·일련번호)은 관리번호가 뭉개진 행을 구간별로 다시 묶는
    # 근거다(files.LINE_SEGMENT_KEY_HEADERS) — 사라지면 그 행들이 공원 전체를 훑는 한 선이 된다.
    "knps_trails": {
        **_pick("source_id", "name", "name_en"),
        "park_office_code": live((), ("공원사무소코드",)),
        "class_code": live((), ("분류코드",)),
        "serial": live((), ("일련번호",)),
    },
    "knps_hazard_zones": _pick("source_id", "name"),
    "knps_park_boundaries": {
        "source_id": live(_SOURCE_ID_CODES, _SOURCE_ID_KOREAN + _PARK_BOUNDARY_ID_HEADERS),
        "name": live(_NAME_CODES, _NAME_KOREAN + _PARK_BOUNDARY_NAME_HEADERS),
    },
    # 보호지역은 WDPA id·이름이 있을 때만 WDPA 규칙을 탄다. 없으면 공용 후보로 떨어져 행 hash
    # id가 되므로 공용 별칭이 아니라 WDPA header만 선언한다.
    "knps_protected_areas": {
        "source_id": live((), _WDPA_ID_HEADERS),
        "name": live((), _WDPA_NAME_HEADERS),
        "name_en": live((), _WDPA_NAME_EN_HEADERS),
    },
    # 선형시설 SHP(시설명·라벨·ID_CD)는 지금도 어느 필드에도 맞지 않는다 — geo 경로가 bare
    # ``ID_CD``를 코드로 읽지 않아 source_id가 행 hash다. 검사할 선언 필드가 없다(빈 표).
    "knps_linear_facilities": {},
}
"""``read_geo_records``가 원천에서 받는다고 선언한 필드."""


def validate_schema_drift_mode(mode: str) -> SchemaDriftMode:
    """``schema_drift`` 인자를 검증한다."""

    if mode not in SCHEMA_DRIFT_MODES:
        raise ValueError(f"schema_drift must be one of {SCHEMA_DRIFT_MODES}, got {mode!r}")
    return mode


_DATA_LIKE = re.compile(
    r"^[-+]?\d+(?:[.,]\d+)*$"  # 숫자(좌표·번호)
    r"|^\d{4}[-./]\d{1,2}"  # 날짜
    r"|^(?:POINT|LINESTRING|POLYGON|MULTI)\w*\s*\(",  # WKT
    re.IGNORECASE,
)
_MAX_HEADER_LENGTH = 60


def header_looks_like_data(header: str) -> bool:
    """header 자리에 값이 온 것처럼 보이는가(header 행이 없는 CSV의 첫 데이터 행)."""

    text = header.strip()
    return bool(_DATA_LIKE.search(text)) or len(text) > _MAX_HEADER_LENGTH


def check_schema_drift(
    dataset_key: str,
    header_sets: Iterable[Iterable[str]],
    schema: Mapping[str, SourceField],
    *,
    bare_codes: bool = False,
    mode: SchemaDriftMode = "raise",
    provider: str = "data.go.kr",
) -> None:
    """한 응답(파일·레이어)의 header 집합에서 선언 필드의 별칭이 모두 사라졌는지 본다.

    ``header_sets``는 행마다의 key 모음이다(CSV/DBF는 모든 행이 같다). 행이 없으면 아무것도
    하지 않는다. 일부 행에만 key가 없는 것은 정상(희소 필드)이고, **모든 행에서** 별칭이 하나도
    없을 때만 형식 변경이다. 검증된 필드가 사라지면 ``mode``를 따르고(기본 raise —
    :class:`KnpsSchemaDriftError`), 미검증 필드만 사라지면 항상 경고다. 모든 drift는 ``knps``
    logger에 header 이름만으로 남는다. header 행이 값처럼 보이면(header 없는 CSV) 그 이름은
    메시지에 싣지 않는다 — 첫 데이터 행의 값이기 때문이다.
    """

    keys: dict[str, None] = {}
    rows = 0
    for header_set in header_sets:
        rows += 1
        for key in header_set:
            keys.setdefault(key)
    if not rows or not schema:
        return
    index = HeaderIndex(keys, bare_codes=bare_codes)
    missing = {
        field: spec.aliases
        for field, spec in schema.items()
        if not index.has(spec.codes, spec.names)
    }
    if not missing:
        return
    unverified_fields = tuple(field for field in missing if not schema[field].verified)
    headerless = any(header_looks_like_data(key) for key in keys if not key.startswith("__"))
    unmapped: tuple[str, ...] = ()
    if not headerless:
        unmapped = tuple(
            key
            for key in keys
            if not key.startswith("__")
            and not any(
                HeaderIndex({key: None}, bare_codes=bare_codes).has(spec.codes, spec.names)
                for spec in schema.values()
            )
        )[:_MAX_UNMAPPED_KEYS]
    detail = "; ".join(
        f"{field}<-{list(aliases)}" + ("[미검증]" if field in unverified_fields else "")
        for field, aliases in missing.items()
    )
    unmapped_text = (
        f"header row looks like data (headerless file?) — {len(keys)} column names withheld"
        if headerless
        else f"unmapped headers={list(unmapped)}"
    )
    message = (
        f"KNPS dataset {dataset_key} schema drift: no header for declared fields "
        f"({detail}) in any of {rows} rows; {unmapped_text}"
    )
    if mode == "warn" or len(unverified_fields) == len(missing):
        _LOGGER.warning(message)
        return
    _LOGGER.error(message)
    raise KnpsSchemaDriftError(
        message,
        provider=provider,
        endpoint=dataset_key,
        missing_fields=missing,
        unmapped_keys=unmapped,
        unverified_fields=unverified_fields,
    )


# ---------------------------------------------------------------------------
# Geometry → WKT / 대표점 (순수 Python, geo extra 불필요)
# ---------------------------------------------------------------------------

_WKT_KEYWORDS = {
    "Point": "POINT",
    "MultiPoint": "MULTIPOINT",
    "LineString": "LINESTRING",
    "MultiLineString": "MULTILINESTRING",
    "Polygon": "POLYGON",
    "MultiPolygon": "MULTIPOLYGON",
}


def _fmt_number(value: object) -> str:
    if isinstance(value, float):
        # round-trip 가능한 최단 표현. 정수형 float은 .0을 떼서 깔끔하게.
        return repr(int(value)) if value.is_integer() else repr(value)
    return str(value)


def _fmt_position(position: object) -> str:
    if not isinstance(position, (tuple, list)):
        return _fmt_number(position)
    return " ".join(_fmt_number(item) for item in position)


def _fmt_positions(node: object) -> str:
    if not isinstance(node, (tuple, list)) or not node:
        return "()"
    if all(isinstance(item, (int, float)) for item in node):
        return _fmt_position(node)
    return "(" + ", ".join(_fmt_positions(child) for child in node) + ")"


def geometry_to_wkt(geometry: Geometry) -> str:
    """:class:`Geometry`(GeoJSON 호환)를 WKT 문자열로 변환한다."""

    keyword = _WKT_KEYWORDS[geometry.type]
    coordinates = geometry.coordinates
    if geometry.type == "Point":
        return f"{keyword} ({_fmt_position(coordinates)})"
    return f"{keyword} {_fmt_positions(coordinates)}"


def _flatten_positions(node: object) -> list[tuple[float, ...]]:
    if (
        isinstance(node, (tuple, list))
        and node
        and all(isinstance(item, (int, float)) for item in node)
    ):
        return [tuple(float(v) for v in node)]
    if isinstance(node, (tuple, list)):
        result: list[tuple[float, ...]] = []
        for child in node:
            result.extend(_flatten_positions(child))
        return result
    return []


def representative_point(geometry: Geometry) -> tuple[float | None, float | None]:
    """geometry의 대표점(lon, lat)을 구한다.

    Point는 좌표 그대로, 그 외는 모든 정점의 산술평균(근사 centroid)을 돌려준다.
    """

    positions = _flatten_positions(geometry.coordinates)
    if not positions:
        return (None, None)
    if geometry.type == "Point":
        first = positions[0]
        return (first[0], first[1])
    lon = sum(pos[0] for pos in positions) / len(positions)
    lat = sum(pos[1] for pos in positions) / len(positions)
    return (lon, lat)
