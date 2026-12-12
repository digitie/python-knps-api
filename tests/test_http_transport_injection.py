"""``http_transport=`` 주입 — 라이브러리 세션이 주입 transport로 보내고, 닫지 않는다."""

from __future__ import annotations

import httpx
import pytest

from knps import KnpsClient
from knps._http import KnpsHttp


class RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.closed = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/moved":
            return httpx.Response(302, headers={"location": "https://www.data.go.kr/final"})
        return httpx.Response(200, content=b"a,b\n1,2\n")

    async def aclose(self) -> None:
        self.closed += 1


async def test_client_routes_downloads_and_redirects_through_injected_transport() -> None:
    transport = RecordingTransport()
    async with KnpsClient(http_transport=transport, max_rps=1000) as client:
        data = await client._http.get_bytes("https://www.data.go.kr/moved")
        dataset = next(d for d in client.file_datasets() if d.download_url)
        await client.files.download(dataset.key)
    assert data == b"a,b\n1,2\n"
    assert [r.url.path for r in transport.requests][:2] == ["/moved", "/final"]
    assert len(transport.requests) == 3
    assert transport.requests[0].headers["User-Agent"].startswith("Mozilla/5.0 (compatible; knps/")
    assert transport.closed == 0


async def test_default_session_unchanged() -> None:
    http = KnpsHttp()
    try:
        assert isinstance(http.session, httpx.AsyncClient)
        assert isinstance(http.session._transport, httpx.AsyncHTTPTransport)
        assert http.session.follow_redirects is True
    finally:
        await http.aclose()


def test_session_and_http_transport_together_is_rejected() -> None:
    session = httpx.AsyncClient()
    with pytest.raises(ValueError, match="session or http_transport"):
        KnpsClient(session=session, http_transport=RecordingTransport())


def test_http_transport_type_is_checked() -> None:
    with pytest.raises(TypeError, match="AsyncBaseTransport"):
        KnpsClient(http_transport=object())  # type: ignore[arg-type]
