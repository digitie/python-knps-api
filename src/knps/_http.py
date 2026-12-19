"""KNPS 파일 다운로드용 비동기 HTTP helper."""

from __future__ import annotations

import asyncio
from typing import Any, Protocol, cast

import httpx

from ._httpx import send_after_token
from ._ratelimit import AsyncTokenBucket
from ._transport import borrow_transport, reject_session_with_transport
from .exceptions import (
    KnpsAuthError,
    KnpsRateLimitError,
    KnpsRequestError,
    KnpsServerError,
)


class ResponseLike(Protocol):
    status_code: int
    text: str
    content: bytes


class AsyncSessionLike(Protocol):
    async def get(self, url: str, **kwargs: Any) -> ResponseLike: ...

    async def aclose(self) -> None: ...


def _new_session(
    timeout: float, *, http_transport: httpx.AsyncBaseTransport | None = None
) -> AsyncSessionLike:
    """기본 세션. ``http_transport``를 주면 그 transport로 보내고 닫지 않는다(호출자 소유)."""

    extra: dict[str, Any] = {}
    if http_transport is not None:
        extra["transport"] = borrow_transport(http_transport)
    return cast(
        AsyncSessionLike,
        httpx.AsyncClient(
            **extra,
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (compatible; knps/0.1; "
                    "+https://github.com/digitie/python-knps-api)"
                )
            },
        ),
    )


class KnpsHttp:
    """파일 다운로드와 data.go.kr detail asset fetch를 처리하는 비동기 HTTP 클라이언트."""

    def __init__(
        self,
        *,
        timeout: float = 10.0,
        session: AsyncSessionLike | None = None,
        max_rps: float | None = 5.0,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        reject_session_with_transport(session, http_transport)
        self.timeout = timeout
        self._rate_limiter = AsyncTokenBucket(max_rps=max_rps) if max_rps is not None else None
        self.session = session or _new_session(timeout, http_transport=http_transport)
        self._owns_session = session is None

    async def aclose(self) -> None:
        """내부에서 만든 HTTP 세션을 닫는다."""

        if self._owns_session:
            await self.session.aclose()

    async def get_bytes(
        self,
        url: str,
        *,
        max_bytes: int | None = None,
        provider: str = "data.go.kr",
        endpoint: str | None = None,
    ) -> bytes:
        resolved_endpoint = endpoint or url
        if max_bytes is not None:
            if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
                raise KnpsRequestError(
                    "max_bytes must be a non-negative integer",
                    provider=provider,
                    endpoint=resolved_endpoint,
                    failure_kind="config",
                )
            if max_bytes == 0:
                return b""
        if isinstance(self.session, httpx.AsyncClient):
            return await self._get_bytes_streaming(
                self.session,
                url,
                max_bytes=max_bytes,
                provider=provider,
                endpoint=resolved_endpoint,
            )
        response = await self._get_with_retry(url, provider=provider, endpoint=resolved_endpoint)
        _raise_for_status(
            response,
            provider=provider,
            endpoint=resolved_endpoint,
        )
        data = getattr(response, "content", b"")
        return data if max_bytes is None else data[:max_bytes]

    async def _get_with_retry(
        self,
        url: str,
        *,
        provider: str,
        endpoint: str,
    ) -> ResponseLike:
        """3회 재시도하면서 네트워크 오류와 일시적 5xx/429를 흡수한다.

        idempotent GET이라 5xx/429 재시도는 안전하고, data.go.kr은 대용량
        파일 다운로드 도중 일시적 503/504를 흘리는 경향이 있다. 마지막
        시도가 여전히 5xx/429면 그대로 반환해서 ``_raise_for_status``가
        구조화된 예외로 변환한다.
        """

        last_error: httpx.HTTPError | None = None
        for attempt in range(3):
            if self._rate_limiter is not None:
                await self._rate_limiter.acquire()
            try:
                response = await self.session.get(url, timeout=self.timeout)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt == 2:
                    break
                await asyncio.sleep(0.25 * (attempt + 1))
                continue

            if attempt < 2 and _should_retry_status(response.status_code):
                await asyncio.sleep(0.25 * (attempt + 1))
                continue
            return response

        raise KnpsRequestError(
            f"request failed: {last_error}",
            provider=provider,
            endpoint=endpoint,
            failure_kind="network",
        ) from last_error

    async def _get_bytes_streaming(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        max_bytes: int | None,
        provider: str,
        endpoint: str,
    ) -> bytes:
        """스트리밍으로 응답을 받아 max_bytes를 넘는 즉시 다운로드를 중단한다."""

        last_error: httpx.HTTPError | None = None
        for attempt in range(3):
            if self._rate_limiter is not None:
                await self._rate_limiter.acquire()
            try:
                response = await send_after_token(
                    client,
                    client.build_request("GET", url, timeout=self.timeout),
                    self._rate_limiter,
                    stream=True,
                )
                should_retry = False
                retry_delay = 0.25 * (attempt + 1)
                try:
                    if attempt < 2 and _should_retry_status(response.status_code):
                        should_retry = True
                        retry_delay = _retry_delay(response, attempt)
                    else:
                        if response.status_code >= 400:
                            await response.aread()
                        _raise_for_status(
                            cast(ResponseLike, response), provider=provider, endpoint=endpoint
                        )
                        chunks = bytearray()
                        async for chunk in response.aiter_bytes():
                            chunks.extend(chunk)
                            if max_bytes is not None and len(chunks) >= max_bytes:
                                break
                        return bytes(chunks[:max_bytes]) if max_bytes is not None else bytes(chunks)
                finally:
                    await response.aclose()
                if should_retry:
                    await asyncio.sleep(retry_delay)
                    continue
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt == 2:
                    break
                await asyncio.sleep(0.25 * (attempt + 1))
                continue

        raise KnpsRequestError(
            f"request failed: {last_error}",
            provider=provider,
            endpoint=endpoint,
            failure_kind="network",
        ) from last_error


def _should_retry_status(status: int) -> bool:
    """일시적 실패로 보고 GET을 재시도해도 되는 status 집합."""

    return status >= 500 or status == 429


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    default = 0.25 * (attempt + 1)
    header = response.headers.get("Retry-After")
    if header is not None:
        try:
            seconds = float(header.strip())
        except ValueError:
            return default
        if seconds >= 0:
            return min(seconds, 10.0)
    return default


def _raise_for_status(
    response: ResponseLike,
    *,
    provider: str,
    endpoint: str,
) -> None:
    status = response.status_code
    if status < 400:
        return
    message = response.text[:300]
    error_cls: type[KnpsRequestError | KnpsAuthError | KnpsRateLimitError | KnpsServerError]
    if status in {401, 403}:
        error_cls = KnpsAuthError
        failure_kind = "auth"
    elif status == 429:
        error_cls = KnpsRateLimitError
        failure_kind = "rate_limit"
    elif status >= 500:
        error_cls = KnpsServerError
        failure_kind = "server"
    else:
        error_cls = KnpsRequestError
        failure_kind = "request"
    raise error_cls(
        f"http {status}: {message}",
        provider=provider,
        endpoint=endpoint,
        status_code=status,
        failure_kind=failure_kind,
    )
