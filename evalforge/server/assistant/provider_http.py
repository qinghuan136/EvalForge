"""Outbound HTTP for user-configured model endpoints."""

import asyncio
import ipaddress
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx2

from ..config import origin_of
from ..errors import APIError


def require_model_origin(base_url: str, trusted_origins: tuple[str, ...]) -> None:
    if origin_of(base_url) not in trusted_origins and httpx2.URL(base_url).scheme != "https":
        raise APIError(422, "assistant_model_origin_forbidden", "个人模型服务须使用 HTTPS 或部署方信任的地址")


async def _public_address(host: str, port: int) -> str:
    answers = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(answer[4][0]) for answer in answers]
    for address in addresses:
        checked = getattr(address, "ipv4_mapped", None) or address
        if not checked.is_global or checked.is_multicast:
            raise APIError(422, "assistant_model_origin_forbidden", "个人模型地址解析到了非公网网络")
    if not addresses:
        raise OSError("Model host did not resolve")
    return str(min(addresses, key=lambda address: address.version))


class _ModelTransport(httpx2.AsyncBaseTransport):
    def __init__(self, origin: str, address: str | None):
        self.origin, self.address = origin, address
        self.transport = httpx2.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if origin_of(str(request.url)) != self.origin:
            raise APIError(422, "assistant_model_origin_forbidden", "模型请求的目标地址发生变化")
        if self.address is None:
            return await self.transport.handle_async_request(request)
        # Connect to the validated IP. Retain the model hostname for TLS verification and HTTP Host.
        pinned = httpx2.Request(
            request.method, request.url.copy_with(host=self.address), headers=request.headers, stream=request.stream,
            extensions={**request.extensions, "sni_hostname": request.url.raw_host.decode("ascii")},
        )
        return await self.transport.handle_async_request(pinned)

    async def aclose(self) -> None:
        await self.transport.aclose()


@asynccontextmanager
async def personal_model_http(base_url: str, trusted_origins: tuple[str, ...]) -> AsyncIterator[httpx2.AsyncClient]:
    require_model_origin(base_url, trusted_origins)
    origin = origin_of(base_url)
    address = None
    if origin not in trusted_origins:
        url = httpx2.URL(base_url)
        try:
            async with asyncio.timeout(5):
                address = await _public_address(url.host, url.port or 443)
        except (OSError, TimeoutError):
            raise APIError(502, "assistant_connection_failed", "无法解析模型服务地址") from None
    async with httpx2.AsyncClient(transport=_ModelTransport(origin, address), trust_env=False, follow_redirects=False,
                                  timeout=httpx2.Timeout(60, connect=5)) as client:
        yield client
