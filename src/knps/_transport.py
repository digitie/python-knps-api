"""호출자가 주입한 httpx transport를 빌려 쓰는 래퍼.

``http_transport=``로 받은 transport는 호출자 소유다. 라이브러리가 만든 ``httpx.AsyncClient``가
닫힐 때 transport까지 닫지 않도록, 요청은 그대로 넘기고 ``aclose``는 아무것도 하지 않는
proxy로 감싼다. 닫기는 호출자 몫이다.
"""

from __future__ import annotations

import httpx


class BorrowedAsyncTransport(httpx.AsyncBaseTransport):
    """요청만 위임하고 닫기는 위임하지 않는 비동기 transport proxy."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        """주입 transport는 호출자 소유라 닫지 않는다."""


def borrow_transport(
    http_transport: httpx.AsyncBaseTransport | None,
) -> httpx.AsyncBaseTransport | None:
    """주입 transport를 닫지 않는 proxy로 감싼다(``None``은 그대로)."""

    if http_transport is None:
        return None
    if not isinstance(http_transport, httpx.AsyncBaseTransport):
        raise TypeError("http_transport must be an httpx.AsyncBaseTransport")
    return BorrowedAsyncTransport(http_transport)


def reject_session_with_transport(session: object, http_transport: object) -> None:
    """``session``과 ``http_transport``는 함께 줄 수 없다(어느 쪽이 쓰일지 모호하다)."""

    if session is not None and http_transport is not None:
        raise ValueError("pass either session or http_transport, not both")
