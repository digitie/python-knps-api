"""다운로드 파일 bytes를 Pydantic DTO로 읽는 helper."""

from __future__ import annotations

import csv
import io
import zipfile
import zlib
from typing import Literal

from .exceptions import KnpsParseError
from .models import CsvPreview, CsvPreviewRow, FileArtifact, FileDataset, FileMember

CSV_SUFFIXES = (".csv", ".txt")
TEXT_ENCODINGS = ("utf-8-sig", "utf-8", "cp949", "euc-kr")
_MAX_ZIP_MEMBERS = 10_000
_MAX_MEMBER_BYTES = 256 * 1024 * 1024
_MAX_TOTAL_UNCOMPRESSED_BYTES = 512 * 1024 * 1024


def read_file_artifact(
    dataset: FileDataset,
    data: bytes,
    *,
    preview_rows: int = 5,
    truncated: bool = False,
) -> FileArtifact:
    """다운로드 파일을 archive/text 구조만 읽어서 DTO로 변환한다.

    ``truncated``는 호출자가 ``max_bytes``로 다운로드를 일부러 잘랐는지
    여부를 그대로 전달하는 값이다(이 함수는 재판단하지 않는다) — 잘린
    bytes에서 읽은 구조/preview가 완전한 파일처럼 보이지 않도록
    :class:`FileArtifact.truncated`에 남긴다.
    """

    if zipfile.is_zipfile(io.BytesIO(data)):
        return _read_zip_artifact(dataset, data, preview_rows=preview_rows, truncated=truncated)

    preview = _read_csv_preview(None, data, preview_rows=preview_rows)
    kind: Literal["csv", "binary"] = "csv" if preview is not None else "binary"
    return FileArtifact(
        dataset_key=dataset.key,
        data_go_id=dataset.data_go_id,
        kind=kind,
        size_bytes=len(data),
        csv_previews=() if preview is None else (preview,),
        truncated=truncated,
    )


def _read_zip_artifact(
    dataset: FileDataset,
    data: bytes,
    *,
    preview_rows: int,
    truncated: bool = False,
) -> FileArtifact:
    members: list[FileMember] = []
    previews: list[CsvPreview] = []
    total_read = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infolist = archive.infolist()
            if len(infolist) > _MAX_ZIP_MEMBERS:
                raise KnpsParseError(
                    f"ZIP for dataset {dataset.key} has too many members "
                    f"({len(infolist)} > {_MAX_ZIP_MEMBERS})",
                    provider=dataset.provider,
                    endpoint=dataset.key,
                    failure_kind="zip_bomb",
                )
            for info in infolist:
                if info.is_dir():
                    continue
                decoded_name = _decode_zip_member_name(info)
                members.append(
                    FileMember(
                        name=decoded_name,
                        size_bytes=info.file_size,
                        compressed_size_bytes=info.compress_size,
                    )
                )
                if decoded_name.lower().endswith(CSV_SUFFIXES):
                    member_bytes = _read_zip_member(
                        archive,
                        info,
                        decoded_name,
                        remaining_total_bytes=_MAX_TOTAL_UNCOMPRESSED_BYTES - total_read,
                    )
                    total_read += len(member_bytes)
                    preview = _read_csv_preview(
                        decoded_name,
                        member_bytes,
                        preview_rows=preview_rows,
                    )
                    if preview is not None:
                        previews.append(preview)
    except KnpsParseError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as error:
        raise KnpsParseError(
            f"failed to read ZIP archive for dataset {dataset.key}: {error}",
            provider=dataset.provider,
            endpoint=dataset.key,
            failure_kind="zip",
        ) from error
    return FileArtifact(
        dataset_key=dataset.key,
        data_go_id=dataset.data_go_id,
        kind="zip",
        size_bytes=len(data),
        members=tuple(members),
        csv_previews=tuple(previews),
        truncated=truncated,
    )


def _read_csv_preview(
    member_name: str | None,
    data: bytes,
    *,
    preview_rows: int,
) -> CsvPreview | None:
    decoded = _decode_text(data)
    if decoded is None:
        return None
    text, encoding = decoded

    if not text or "\x00" in text:
        return None

    # csv.reader가 직접 텍스트 스트림을 받게 해서 quoted multi-line cell을 보존한다.
    rows = _parse_csv_rows(text, member_name=member_name)
    if not rows or len(rows[0]) < 2:
        return None

    headers = tuple(_clean_header(header, index) for index, header in enumerate(rows[0]))
    header_count = len(headers)
    preview_values: list[CsvPreviewRow] = []
    for raw_row in rows[1 : 1 + preview_rows]:
        # header_count보다 짧으면 None으로 패딩, 길면 나머지를 extra_fields로 보존.
        in_header_vals: list[str | None] = list(raw_row[:header_count])
        in_header_vals.extend([None] * (header_count - len(in_header_vals)))
        extra = tuple(raw_row[header_count:])
        pairs = tuple(zip(headers, in_header_vals, strict=True))
        preview_values.append(CsvPreviewRow(values=pairs, extra_fields=extra))

    return CsvPreview(
        member_name=member_name,
        encoding=encoding,
        headers=headers,
        rows=tuple(preview_values),
    )


def read_all_csv_rows(data: bytes) -> tuple[str | None, list[dict[str, str | None]]]:
    """다운로드 bytes에서 **첫 번째 CSV member의 모든 행**을 읽는다.

    preview처럼 행 수를 제한하지 않고 전부 읽어서, header→value 순서 보존
    매핑(dict)의 list로 돌려준다. ZIP이면 처음 발견되는 CSV/TXT member 하나만
    읽는다(KNPS ZIP은 보통 CSV 1개 + SHP/HWP 부속 파일 구성이며, 간혹 중복
    사본 CSV가 들어 있어 모두 읽으면 행이 중복되므로 첫 member로 한정한다).

    반환값은 ``(member_name, rows)``. CSV를 찾지 못하면 ``KnpsParseError``를 던진다.
    header보다 짧은 행은 ``None``으로 패딩, 긴 행의 trailing 값은
    ``__extra_{n}__`` key로 보존한다.
    """

    if zipfile.is_zipfile(io.BytesIO(data)):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                infolist = archive.infolist()
                if len(infolist) > _MAX_ZIP_MEMBERS:
                    raise KnpsParseError(
                        f"ZIP archive has too many members ({len(infolist)} > {_MAX_ZIP_MEMBERS})",
                        failure_kind="zip_bomb",
                    )
                for info in infolist:
                    if info.is_dir():
                        continue
                    name = _decode_zip_member_name(info)
                    if name.lower().endswith(CSV_SUFFIXES):
                        member_bytes = _read_zip_member(archive, info, name)
                        return name, _read_all_csv_rows_bytes(member_bytes, member_name=name)
        except KnpsParseError:
            raise
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as error:
            raise KnpsParseError(
                f"failed to read ZIP archive: {error}",
                failure_kind="zip",
            ) from error
        raise KnpsParseError("no CSV/TXT member found in ZIP archive", failure_kind="csv")
    return None, _read_all_csv_rows_bytes(data)


def _read_all_csv_rows_bytes(
    data: bytes,
    *,
    member_name: str | None = None,
) -> list[dict[str, str | None]]:
    decoded = _decode_text(data)
    if decoded is None:
        target = f" {member_name!r}" if member_name else ""
        raise KnpsParseError(
            f"could not decode CSV bytes{target} with any of {TEXT_ENCODINGS}",
            failure_kind="csv",
        )
    text, _encoding = decoded
    if not text:
        return []
    rows = _parse_csv_rows(text, member_name=member_name)
    if not rows or len(rows[0]) < 1:
        return []
    headers = [_clean_header(header, index) for index, header in enumerate(rows[0])]
    header_count = len(headers)
    records: list[dict[str, str | None]] = []
    for raw_row in rows[1:]:
        record: dict[str, str | None] = {}
        for index, header in enumerate(headers):
            record[header] = raw_row[index] if index < len(raw_row) else None
        for extra_index, value in enumerate(raw_row[header_count:]):
            record[f"__extra_{extra_index + 1}__"] = value
        records.append(record)
    return records


def _check_member_size(info: zipfile.ZipInfo, member_name: str) -> None:
    if info.file_size > _MAX_MEMBER_BYTES:
        raise KnpsParseError(
            f"ZIP member {member_name!r} is {info.file_size} bytes uncompressed, "
            f"exceeding the {_MAX_MEMBER_BYTES}-byte limit",
            failure_kind="zip_bomb",
        )


def _read_zip_member(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    member_name: str,
    *,
    max_member_bytes: int | None = None,
    remaining_total_bytes: int | None = None,
) -> bytes:
    """ZIP member를 실제 압축 해제 크기 상한을 강제하며 읽는다.

    ZIP central directory의 ``info.file_size``는 조작될 수 있으므로, 헤더 사전 검사에 더해
    실제 스트림도 ``limit + 1``까지만 읽어 ZIP bomb을 차단한다.
    """

    member_limit = _MAX_MEMBER_BYTES if max_member_bytes is None else max_member_bytes
    if info.file_size > member_limit:
        raise KnpsParseError(
            f"ZIP member {member_name!r} is {info.file_size} bytes uncompressed, "
            f"exceeding the {member_limit}-byte limit",
            failure_kind="zip_bomb",
        )
    limit = (
        min(member_limit, max(remaining_total_bytes, 0))
        if remaining_total_bytes is not None
        else member_limit
    )
    with archive.open(info) as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise KnpsParseError(
            f"ZIP member {member_name!r} uncompressed payload exceeds byte limit ({limit} bytes)",
            failure_kind="zip_bomb",
        )
    return data


def _parse_csv_rows(text: str, *, member_name: str | None = None) -> list[list[str]]:
    try:
        return list(csv.reader(io.StringIO(text)))
    except csv.Error as error:
        target = f" {member_name!r}" if member_name else ""
        raise KnpsParseError(
            f"failed to parse CSV rows{target}: {error}",
            failure_kind="csv",
        ) from error


def _decode_text(data: bytes) -> tuple[str, str] | None:
    for encoding in TEXT_ENCODINGS:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        return text, encoding
    return None


def _clean_header(value: str, index: int) -> str:
    header = value.strip().lstrip("\ufeff")
    return header or f"field_{index + 1}"


def _decode_zip_member_name(info: zipfile.ZipInfo) -> str:
    """ZIP entry name을 한글 친화적으로 디코드한다.

    KNPS 파일들은 대부분 cp949 raw bytes filename으로 저장되어 있어서,
    Python ``zipfile``이 cp437로 한 번 디코드한 결과를 다시 cp437 bytes로
    되돌린 뒤 cp949로 디코드하면 원본 한글이 복원된다. UTF-8 flag(0x800)가
    켜진 utf-8 filename은 cp437 인코드 단계에서 자연스럽게 ``UnicodeError``가
    나서 원본 이름을 그대로 돌려준다.
    """

    name = info.filename
    try:
        return name.encode("cp437").decode("cp949")
    except UnicodeError:
        return name
