"""Entry point: ``Compute`` and the module-level ``compute`` instance."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Literal

import httpx

from ._client import ClientConfig, PlatformClient
from .exceptions import MARKET_CODES, ApiError, ClientError, SandboxNotFoundError
from .sandbox import SANDBOXES, Sandbox
from .types import SandboxInfo, SandboxSize

_CREATE_REQUEST_TIMEOUT_S = 310.0
_CREATE_DEADLINE_S = 6 * 60.0
_CREATE_POLL_S = 2.0
_CREATE_REPLAY_MAX_S = 15.0


def build_create_body(
    *,
    size: SandboxSize | None = None,
    cpus: float | None = None,
    memory_mb: int | None = None,
    disk_mb: int | None = None,
    provider: str | None = None,
    provider_order: Sequence[str] | None = None,
    credential_source: Literal["auto", "byok", "house"] | None = None,
    image: str | None = None,
    snapshot_id: str | None = None,
    timeout: float | None = None,
    label: str | None = None,
    secrets: Sequence[str] | None = None,
    region_class: str | None = None,
    max_price: Mapping[str, Any] | None = None,
    order_type: str | None = None,
    idempotency_key: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Maps keyword options to the ``POST /api/v1/sandboxes`` body."""
    resources = {
        key: value
        for key, value in (("cpus", cpus), ("memoryMb", memory_mb), ("ephemeralDiskMb", disk_mb))
        if value is not None
    }
    if size and resources:
        raise ClientError("bad_request", "Pass size or cpus/memory_mb/disk_mb, not both")
    if provider and provider_order:
        raise ClientError("bad_request", "Pass provider or provider_order, not both")
    if credential_source and not provider:
        raise ClientError("bad_request", "credential_source requires provider")
    body: dict[str, Any] = dict(extra or {})
    optional = {
        "size": size,
        "resources": resources or None,
        "provider": provider,
        "providerOrder": list(provider_order) if provider_order else None,
        "credentialSource": credential_source,
        "image": image,
        "snapshotId": snapshot_id,
        "timeoutMs": int(timeout * 1000) if timeout is not None else None,
        "label": label,
        "secrets": list(secrets) if secrets is not None else None,
        "regionClass": region_class,
        "maxPrice": dict(max_price) if max_price else None,
        "orderType": order_type,
    }
    body.update({key: value for key, value in optional.items() if value is not None})
    body["idempotencyKey"] = idempotency_key or f"sdk-create:{uuid.uuid4()}"
    return body


class SandboxManager:
    def __init__(self, compute: Compute) -> None:
        self._compute = compute

    async def create(self, *, env: Mapping[str, str] | None = None, **options: Any) -> Sandbox:
        """Create a sandbox and wait until it is running.

        Options: ``size``, ``cpus``/``memory_mb``/``disk_mb``, ``provider`` (pin one, with optional
        ``credential_source`` ``"auto"``/``"byok"``/``"house"``) or ``provider_order``, ``image``,
        ``snapshot_id``, ``timeout`` (lifetime, seconds), ``label``, ``secrets``, ``region_class``,
        ``max_price``, ``order_type``,
        ``idempotency_key``, ``extra`` (raw body fields). ``env`` is applied to every
        command. With no options the platform routes to its default provider.

        A network failure or server error replays the create under the same
        idempotency key, so one call never boots two sandboxes. If the outcome is
        still unknown after 6 minutes, raises ``ClientError("create_outcome_unknown")``,
        with ``sandbox_id`` set when the platform named the sandbox.
        """
        client = self._compute._client
        body = build_create_body(**options)
        key = body["idempotencyKey"]
        deadline = time.monotonic() + _CREATE_DEADLINE_S
        backoff = _CREATE_POLL_S
        sandbox_id: str | None = None
        refusal: ApiError | None = None

        def outcome_unknown() -> ClientError:
            return ClientError(
                "create_outcome_unknown",
                f"Create did not settle within {_CREATE_DEADLINE_S:.0f}s; a sandbox may exist "
                f"(idempotency key {key}). Check compute.sandbox.list() before retrying.",
                sandbox_id=sandbox_id,
            )

        while True:
            try:
                # This loop replays network failures itself, so each attempt is capped at the time left.
                remaining = max(deadline - time.monotonic(), 1.0)
                data = await client.post(
                    SANDBOXES, body, timeout=min(_CREATE_REQUEST_TIMEOUT_S, remaining), idempotent=False
                )
            except ApiError as error:
                # An unresolved create may still finish; the platform asks for a replay of the same key.
                server_error = error.status >= 500 and error.code not in MARKET_CODES
                if not (error.retryable or server_error or error.code == "sandbox_create_unresolved"):
                    raise
                if error.code == "sandbox_create_unresolved" and refusal is not None:
                    # The provider failed the create and the platform will not try this key again.
                    raise refusal from error
                details = error.details or {}
                if "attempts" in details:
                    # Only a 502 can place again on a replay; other refusals repeat the same answer.
                    if error.status != 502:
                        raise
                    refusal = error
                sandbox_id = details.get("sandboxId") or sandbox_id
                if error.status == 502 and sandbox_id is not None and await self._is_destroyed(sandbox_id):
                    raise ClientError("create_failed", f"Sandbox {sandbox_id} was destroyed: {error}") from error
                delay = error.retry_after_s or backoff
                backoff = min(backoff * 2, _CREATE_REPLAY_MAX_S)
                if time.monotonic() + delay >= deadline:
                    # Placement attempts mean every provider refused, so nothing was created.
                    if "attempts" in details:
                        raise
                    raise outcome_unknown() from error
                await asyncio.sleep(delay)
                continue
            except ClientError as error:
                if error.code == "network_error" and time.monotonic() < deadline:
                    await asyncio.sleep(_CREATE_POLL_S)
                    continue
                if error.code == "network_error":
                    raise outcome_unknown() from error
                raise
            detail = data["sandbox"]
            sandbox_id = detail["id"]
            while detail["status"] == "creating" and time.monotonic() < deadline:
                await asyncio.sleep(_CREATE_POLL_S)
                try:
                    detail = (await client.get(f"{SANDBOXES}/{detail['id']}"))["sandbox"]
                except SandboxNotFoundError:
                    detail = None
                    break
                except ApiError as error:
                    if error.retryable or (error.status >= 500 and error.code not in MARKET_CODES):
                        continue
                    raise
                except ClientError as error:
                    if error.code == "network_error":
                        continue
                    raise
            if detail is None:
                continue
            if detail["status"] == "creating":
                raise outcome_unknown()
            if detail["status"] != "running":
                reason = detail.get("destroyError") or "it is no longer running"
                raise ClientError("create_failed", f"Sandbox {detail['id']} is {detail['status']}: {reason}")
            return Sandbox(client, SandboxInfo.from_api(detail), env=env)

    async def _is_destroyed(self, sandbox_id: str) -> bool:
        try:
            return (await self.get(sandbox_id)).info.status == "destroyed"
        except (ApiError, ClientError):
            return False

    async def get(self, sandbox_id: str, *, env: Mapping[str, str] | None = None) -> Sandbox:
        """Attach to an existing sandbox. Raises ``SandboxNotFoundError``."""
        data = await self._compute._client.get(f"{SANDBOXES}/{sandbox_id}")
        return Sandbox(self._compute._client, SandboxInfo.from_api(data["sandbox"]), env=env)

    async def list(self, *, status: str | None = "running", limit: int = 100) -> list[SandboxInfo]:
        """List this org's sandboxes, following pagination."""
        results: list[SandboxInfo] = []
        cursor: str | None = None
        while True:
            data = await self._compute._client.get(
                SANDBOXES, params={"status": status, "limit": limit, "cursor": cursor}
            )
            results.extend(SandboxInfo.from_api(item) for item in data.get("sandboxes") or [])
            cursor = data.get("nextCursor")
            if not cursor:
                return results

    async def destroy(self, sandbox_id: str) -> None:
        try:
            await self._compute._client.delete(f"{SANDBOXES}/{sandbox_id}")
        except SandboxNotFoundError:
            pass


class Compute:
    """Client for the ComputeSDK platform.

    ``api_key`` defaults to ``COMPUTESDK_API_KEY`` (also reads ``COMPUTE_API_KEY``).
    ``base_url`` defaults to ``https://platform.computesdk.com``; other hosts need
    ``allow_untrusted_host=True``. ``org`` selects an org for OAuth tokens that span
    several. Configuration is read on first use, so the module-level ``compute``
    picks up environment variables set after import.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        org: str | None = None,
        allow_untrusted_host: bool = False,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url
        self._org = org
        self._allow_untrusted_host = allow_untrusted_host
        self._http_client = http_client
        self._platform: PlatformClient | None = None
        self.sandbox = SandboxManager(self)

    @property
    def _client(self) -> PlatformClient:
        if self._platform is None:
            self._platform = PlatformClient(
                ClientConfig.resolve(
                    api_key=self._api_key,
                    base_url=self._base_url,
                    org=self._org,
                    allow_untrusted_host=self._allow_untrusted_host,
                ),
                http_client=self._http_client,
            )
        return self._platform

    async def aclose(self) -> None:
        if self._platform is not None:
            await self._platform.aclose()
            self._platform = None

    async def __aenter__(self) -> Compute:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()


compute = Compute()
