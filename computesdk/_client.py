"""HTTP transport for the ComputeSDK platform API."""

from __future__ import annotations

import asyncio
import json
import os
import random
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from ._version import __version__
from .exceptions import ApiError, ClientError

DEFAULT_BASE_URL = "https://platform.computesdk.com"
API_KEY_ENV_VARS = ("COMPUTESDK_API_KEY", "COMPUTE_API_KEY", "BENCHMARKS_PLATFORM_API_KEY")
BASE_URL_ENV_VARS = ("COMPUTESDK_BASE_URL", "COMPUTE_PLATFORM_URL", "BENCHMARKS_PLATFORM_URL")
ORG_ENV_VARS = ("COMPUTESDK_ORG", "COMPUTE_ORG")
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
_MAX_RATE_LIMIT_RETRIES = 3
_MAX_NETWORK_RETRIES = 2


def _first_env(names: tuple[str, ...]) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


def _is_trusted_host(host: str) -> bool:
    host = host.lower()
    return host == "computesdk.com" or host.endswith(".computesdk.com") or host in _LOOPBACK_HOSTS


def _validate_base_url(base_url: str, allow_untrusted_host: bool) -> str:
    parts = urlsplit(base_url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http") or not host:
        raise ClientError("invalid_base_url", f"base_url must be an http(s) URL, got {base_url!r}")
    if parts.scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise ClientError(
            "insecure_base_url", "Refusing to send credentials over plaintext HTTP to a non-loopback host"
        )
    if not allow_untrusted_host and not _is_trusted_host(host):
        raise ClientError(
            "untrusted_host",
            f"Refusing to send the API key to {host}; pass allow_untrusted_host=True to trust it",
        )
    return base_url.rstrip("/")


@dataclass(frozen=True)
class ClientConfig:
    """Resolved connection settings. Arguments win over environment variables."""

    api_key: str
    base_url: str = DEFAULT_BASE_URL
    org: str | None = None

    @classmethod
    def resolve(
        cls,
        api_key: str | None = None,
        base_url: str | None = None,
        org: str | None = None,
        allow_untrusted_host: bool = False,
    ) -> ClientConfig:
        key = api_key or _first_env(API_KEY_ENV_VARS)
        if not key:
            raise ClientError(
                "missing_api_key",
                "No ComputeSDK API key. Pass api_key= or set COMPUTESDK_API_KEY "
                "(create one at https://platform.computesdk.com).",
            )
        url = _validate_base_url(base_url or _first_env(BASE_URL_ENV_VARS) or DEFAULT_BASE_URL, allow_untrusted_host)
        return cls(api_key=key, base_url=url, org=org or _first_env(ORG_ENV_VARS))


def _retry_after_seconds(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def _error_from_response(response: httpx.Response) -> ApiError:
    from .exceptions import SandboxNotFoundError

    try:
        body: Any = response.json()
    except ValueError:
        body = response.text or None
    message = None
    if isinstance(body, dict):
        message = body.get("error") or body.get("message")
    if not isinstance(message, str) or not message:
        message = f"HTTP {response.status_code}"
    request_id = body.get("requestId") if isinstance(body, dict) else None
    if isinstance(request_id, str):
        message = f"{message} (request {request_id})"
    cls = SandboxNotFoundError if response.status_code == 404 else ApiError
    return cls(response.status_code, message, body, _retry_after_seconds(response))


class PlatformClient:
    """Authenticated JSON client for ``/api/v1``.

    Retries 429s honoring ``Retry-After`` (up to 3 times), and retries network
    failures for idempotent methods only. Pass ``idempotent=True`` for POSTs that
    carry an idempotency key.
    """

    def __init__(self, config: ClientConfig, *, http_client: httpx.AsyncClient | None = None) -> None:
        self.config = config
        headers = {
            "authorization": f"Bearer {config.api_key}",
            "accept": "application/json",
            "user-agent": f"computesdk-python/{__version__}",
        }
        if config.org:
            headers["x-org-slug"] = config.org
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=15.0),
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=100),
        )
        self._headers = headers

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> PlatformClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def _url(self, path: str) -> str:
        return f"{self.config.base_url}{path}"

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
        idempotent: bool | None = None,
    ) -> Any:
        retry_network = idempotent if idempotent is not None else method in ("GET", "DELETE", "PUT")
        rate_limit_retries = 0
        network_retries = 0
        while True:
            try:
                response = await self._http.request(
                    method,
                    self._url(path),
                    params={k: v for k, v in (params or {}).items() if v is not None} or None,
                    json=json_body,
                    headers=self._headers,
                    timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
                    follow_redirects=False,
                )
            except httpx.TransportError as exc:
                if retry_network and network_retries < _MAX_NETWORK_RETRIES:
                    network_retries += 1
                    await asyncio.sleep(0.5 * 2**network_retries)
                    continue
                raise ClientError("network_error", f"{method} {path} failed: {exc}") from exc
            if response.status_code == 429 and rate_limit_retries < _MAX_RATE_LIMIT_RETRIES:
                rate_limit_retries += 1
                delay = _retry_after_seconds(response)
                await asyncio.sleep(
                    min(delay if delay is not None else 2.0**rate_limit_retries, 30.0) + random.random() / 4
                )
                continue
            if response.status_code >= 300:
                raise _error_from_response(response)
            if response.status_code == 204 or not response.content:
                return None
            return response.json()

    async def get(self, path: str, **kwargs: Any) -> Any:
        return await self.request("GET", path, **kwargs)

    async def post(self, path: str, json_body: Any = None, **kwargs: Any) -> Any:
        return await self.request("POST", path, json_body=json_body, **kwargs)

    async def delete(self, path: str, **kwargs: Any) -> Any:
        return await self.request("DELETE", path, **kwargs)

    async def stream_events(
        self,
        path: str,
        json_body: Any,
        *,
        timeout: float | None = None,
    ) -> AsyncIterator[tuple[str, Any]]:
        """POST and yield ``(event, data)`` pairs from a named-event SSE response."""
        headers = {**self._headers, "accept": "text/event-stream"}
        rate_limit_retries = 0
        while True:
            try:
                async with self._http.stream(
                    "POST",
                    self._url(path),
                    json=json_body,
                    headers=headers,
                    timeout=httpx.Timeout(timeout, connect=15.0) if timeout else httpx.USE_CLIENT_DEFAULT,
                ) as response:
                    if response.status_code == 429 and rate_limit_retries < _MAX_RATE_LIMIT_RETRIES:
                        await response.aread()
                        rate_limit_retries += 1
                        delay = _retry_after_seconds(response)
                        await asyncio.sleep(
                            min(delay if delay is not None else 2.0**rate_limit_retries, 30.0) + random.random() / 4
                        )
                        continue
                    if response.status_code >= 300:
                        await response.aread()
                        raise _error_from_response(response)
                    event = "message"
                    data_lines: list[str] = []
                    async for line in response.aiter_lines():
                        if line == "":
                            if data_lines:
                                yield event, json.loads("\n".join(data_lines))
                            event, data_lines = "message", []
                        elif line.startswith("event:"):
                            event = line[6:].strip()
                        elif line.startswith("data:"):
                            data_lines.append(line[5:].removeprefix(" "))
                    if data_lines:
                        yield event, json.loads("\n".join(data_lines))
                    return
            except httpx.TransportError as exc:
                raise ClientError("network_error", f"POST {path} stream failed: {exc}") from exc
