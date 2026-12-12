"""사용자용 국립공원공단 공개데이터 비동기 클라이언트."""

from __future__ import annotations

from types import TracebackType
from typing import Any

import httpx

from ._http import AsyncSessionLike, KnpsHttp
from .catalog import catalog_entries
from .config import KnpsConfig
from .files import FileDataNamespace
from .models import CatalogEntry, FileDataset
from .records import SchemaDriftMode, validate_schema_drift_mode


class KnpsClient:
    """KNPS 공공데이터 비동기 facade."""

    def __init__(
        self,
        *,
        timeout: float | str | None = None,
        max_rps: float | str | None = None,
        session: AsyncSessionLike | None = None,
        schema_drift: SchemaDriftMode = "raise",
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """``schema_drift``: 원천 header가 바뀌어 선언 필드가 통째로 사라졌을 때의 처리.

        기본 ``"raise"``는 :class:`~knps.exceptions.KnpsSchemaDriftError`, ``"warn"``은
        ``knps`` logger 경고만 남기고 종전처럼 None 필드로 계속한다.

        ``http_transport``: 주면 이 client가 만드는 세션의 모든 요청(redirect 후속 포함)이 그
        ``httpx.AsyncBaseTransport``로 나간다(호출 로그 래퍼 등). User-Agent·timeout·redirect
        정책은 라이브러리 것을 그대로 쓴다. transport는 빌린 것이라 :meth:`aclose`가 닫지
        않는다(호출자 소유). 연결 한도 같은 transport 옵션은 호출자 몫이다. ``session``과 함께
        주면 ``ValueError``.
        """
        self.config = KnpsConfig.from_env(
            timeout=timeout,
            max_rps=max_rps,
        )
        self.timeout = self.config.timeout
        self.schema_drift: SchemaDriftMode = validate_schema_drift_mode(schema_drift)
        self._http = KnpsHttp(
            timeout=self.timeout,
            session=session,
            max_rps=self.config.max_rps,
            http_transport=http_transport,
        )
        self.files = FileDataNamespace(self)
        self.closed = False

    @classmethod
    def from_env(cls, **kwargs: Any) -> KnpsClient:
        """``KnpsClient(...)``의 호환성 alias.

        과거 API에서는 ``DATA_GO_KR_SERVICE_KEY`` 등을 환경 변수로 읽었다.
        keyless 파일 다운로드만 남으면서 이 메서드는 단순히 인자를 그대로
        ``__init__``에 전달한다. 새 코드에서는 ``KnpsClient(...)``를 직접
        호출하는 것을 권장한다.
        """

        return cls(**kwargs)

    @classmethod
    def aio(cls, **kwargs: Any) -> KnpsClient:
        """비동기 클라이언트 생성자."""

        return cls(**kwargs)

    async def __aenter__(self) -> KnpsClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()
        self.closed = True

    def file_datasets(self, category: str | None = None) -> tuple[FileDataset, ...]:
        """정리된 파일데이터 메타데이터를 반환한다."""

        return self.files.datasets(category)

    def catalog(self, category: str | None = None) -> tuple[CatalogEntry, ...]:
        """디버그 UI와 선택 목록에서 쓰는 human-readable 카탈로그를 반환한다."""

        return catalog_entries(category)
