"""Application errors and the uniform JSON error envelope."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)


class AppError(Exception):
    """Base class for expected, client-safe errors."""

    status_code = 500
    code = "internal_error"

    def __init__(
        self, message: str, *, details: Any = None, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.details = details
        self.headers = headers


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"


class ConflictError(AppError):
    status_code = 409
    code = "conflict"


class BadRequestError(AppError):
    status_code = 400
    code = "bad_request"


class UnauthorizedError(AppError):
    """Missing or invalid authentication (401); body is never served."""

    status_code = 401
    code = "unauthorized"


class ForbiddenError(AppError):
    """Authenticated but not allowed (403)."""

    status_code = 403
    code = "forbidden"


class FolderLockedError(AppError):
    """A protected public folder that this visitor has not unlocked (403)."""

    status_code = 403
    code = "locked"


class TooManyRequestsError(AppError):
    """Rate limiting: logins, bearer failures, the public drop folder (429)."""

    status_code = 429
    code = "too_many_requests"


class QuotaExceededError(AppError):
    """A per-uploader quota (or the folder's per-file cap) was exceeded (413)."""

    status_code = 413
    code = "quota_exceeded"


class PayloadTooLargeError(AppError):
    """A request body is larger than the endpoint accepts (413)."""

    status_code = 413
    code = "payload_too_large"


class InsufficientStorageError(AppError):
    """The destination drive has too little free space (507)."""

    status_code = 507
    code = "insufficient_storage"


class ConfigurationError(AppError):
    """An environment/operational problem prevented a managed subsystem from
    being configured (e.g. the Samba config path is not writable or the
    validator binary is missing). 500: the request was fine, the host is not.
    """

    status_code = 500
    code = "configuration_error"


class ServiceUnavailableError(AppError):
    """A required subsystem is temporarily unreachable (e.g. the privileged
    helper socket is down or not configured). 503: retry may help.
    """

    status_code = 503
    code = "service_unavailable"


class RemoteError(AppError):
    """A remote store (SFTP, FTP, WebDAV, S3, Google Drive) refused or failed
    an operation, or could not be reached (Phase 7). 502: the request was
    fine, the upstream was not. Messages never contain credentials.
    """

    status_code = 502
    code = "remote_error"


def _request_id(request: Request) -> str | None:
    value = getattr(request.state, "request_id", None)
    return value if isinstance(value, str) else None


def error_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    details: Any = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "error": {
            "code": code,
            "message": message,
            "details": details,
            "request_id": _request_id(request),
        }
    }
    response = JSONResponse(status_code=status_code, content=body, headers=headers)
    request_id = _request_id(request)
    if request_id:
        response.headers["X-Request-ID"] = request_id
    return response


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError) -> JSONResponse:
        return error_response(
            request, exc.status_code, exc.code, exc.message, exc.details, exc.headers
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return error_response(request, exc.status_code, "http_error", str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"loc": list(err["loc"]), "msg": err["msg"], "type": err["type"]}
            for err in exc.errors()
        ]
        return error_response(
            request, 422, "validation_error", "Request validation failed", details
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.error("unhandled exception", exc_info=exc, extra={"path": request.url.path})
        return error_response(request, 500, "internal_error", "Internal server error")
