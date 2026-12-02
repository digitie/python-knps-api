"""knps 예외 계층."""

from __future__ import annotations

from typing import Any


class KnpsApiError(Exception):
    """모든 knps 예외의 기반 클래스."""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        endpoint: str | None = None,
        status_code: int | None = None,
        result_code: str | None = None,
        failure_kind: str | None = None,
        response: Any | None = None,
        params: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.endpoint = endpoint
        self.status_code = status_code
        self.result_code = result_code
        self.failure_kind = failure_kind
        self.response = response
        self.params = params or {}

    @property
    def metadata(self) -> dict[str, Any]:
        """구조화된 오류 메타데이터를 반환한다."""

        return {
            "provider": self.provider,
            "endpoint": self.endpoint,
            "status_code": self.status_code,
            "result_code": self.result_code,
            "failure_kind": self.failure_kind,
            "params": self.params,
        }


class KnpsAuthError(KnpsApiError):
    """인증 실패 또는 서비스 활용신청 미승인 오류."""


class KnpsRateLimitError(KnpsApiError):
    """쿼터 초과 또는 rate limit 오류."""


class KnpsRequestError(KnpsApiError):
    """잘못된 요청 또는 지원하지 않는 파라미터 오류."""


class KnpsServerError(KnpsApiError):
    """원격 서버 오류."""


class KnpsParseError(KnpsApiError):
    """원격 응답을 파싱할 수 없을 때의 오류."""


class KnpsSchemaDriftError(KnpsParseError):
    """원천 파일의 형식이 바뀌어 선언된 필드의 header가 통째로 사라졌을 때의 오류.

    ``missing_fields``는 사라진 record 필드 → 찾아본 header 별칭, ``unmapped_keys``는
    파일에 있지만 어떤 별칭에도 맞지 않는 header(최대 몇 개), ``unverified_fields``는 사라진 필드 중
    실측 없이 명세로만 아는 것이다. 값은 담지 않는다(header가 값처럼 보이면 header도 싣지 않는다).
    """

    def __init__(
        self,
        message: str,
        *,
        missing_fields: dict[str, tuple[str, ...]],
        unmapped_keys: tuple[str, ...] = (),
        unverified_fields: tuple[str, ...] = (),
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("failure_kind", "schema_drift")
        super().__init__(message, **kwargs)
        self.missing_fields = missing_fields
        self.unmapped_keys = unmapped_keys
        # 사라진 필드 중 실측 없이 명세로만 아는 것(메시지의 ``[미검증]``).
        self.unverified_fields = unverified_fields

    @property
    def metadata(self) -> dict[str, Any]:
        return {
            **super().metadata,
            "missing_fields": self.missing_fields,
            "unmapped_keys": self.unmapped_keys,
            "unverified_fields": self.unverified_fields,
        }


class KnpsStorageError(KnpsApiError):
    """객체 저장소(S3/RustFS) 또는 로컬 스토리지 입출력 실패 시의 오류."""
