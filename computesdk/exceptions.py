"""Errors raised by the ComputeSDK Python client."""

from __future__ import annotations

from typing import Any

MARKET_CODES = frozenset(
    {
        "market_cap_required",
        "market_access_required",
        "limit_not_met",
        "above_protection_limit",
        "insufficient_credits",
        "no_market_capacity",
        "no_provider_configured",
        "market_lane_not_approved",
    }
)

_STATUS_CODES = {
    400: "bad_request",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "payload_too_large",
    429: "rate_limited",
}


def code_for_status(status: int) -> str:
    if status in _STATUS_CODES:
        return _STATUS_CODES[status]
    return "server_error" if status >= 500 else "http_error"


class ComputeError(Exception):
    """Base class for every error this package raises."""

    code: str = "error"


class ClientError(ComputeError):
    """An error raised by the client before or instead of an API call.

    ``sandbox_id`` names the sandbox a create may have left behind, when the platform reported one.
    """

    def __init__(self, code: str, message: str, *, sandbox_id: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.sandbox_id = sandbox_id


class ApiError(ComputeError):
    """A non-2xx response from the platform API.

    ``code`` is the platform's ``details.code``, else ``code``, else a code derived
    from the HTTP status. ``retryable`` is true for 429/502/503/504 unless the code is
    a market code, which never changes on retry.
    """

    def __init__(
        self,
        status: int,
        message: str,
        body: Any = None,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.body = body
        self.retry_after_s = retry_after_s
        details = body.get("details") if isinstance(body, dict) else None
        self.details: dict[str, Any] | None = details if isinstance(details, dict) else None
        detail_code = self.details.get("code") if self.details else None
        body_code = body.get("code") if isinstance(body, dict) else None
        if isinstance(detail_code, str):
            self.code = detail_code
        elif isinstance(body_code, str):
            self.code = body_code
        else:
            self.code = code_for_status(status)
        self.retryable = self.code not in MARKET_CODES and status in (429, 502, 503, 504)


class SandboxNotFoundError(ApiError):
    """The sandbox does not exist or belongs to another organization."""


class CommandTimeoutError(ComputeError):
    code = "command_timeout"


__all__ = [
    "ApiError",
    "ClientError",
    "CommandTimeoutError",
    "ComputeError",
    "MARKET_CODES",
    "SandboxNotFoundError",
    "code_for_status",
]
