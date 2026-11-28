import base64
import binascii
import hashlib
import hmac
import logging
import os
import re
import time
import uuid
from typing import Annotated

from fastapi import Depends, Request
from starlette.responses import JSONResponse

logger = logging.getLogger("orderharbor")


class APIError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def success(message: str, data=None) -> dict:
    result = {"success": True, "message": message}
    if data is not None:
        result["data"] = data
    return result


def failure(status: int, message: str, **extra) -> JSONResponse:
    return JSONResponse({"success": False, "message": message, **extra}, status_code=status)


def required(form, name: str, max_length: int | None = None) -> str:
    value = form.get(name)
    if not isinstance(value, str) or not value:
        raise APIError(400, f"{name} is required")
    if max_length and len(value) > max_length:
        raise APIError(400, f"{name} must be at most {max_length} characters")
    return value


def integer(value: str, name: str, *, positive=False) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[+-]?[0-9]{1,19}", value):
        raise APIError(400, f"{name} must be int64")
    number = int(value)
    if not -(2**63) <= number < 2**63:
        raise APIError(400, f"{name} must be int64")
    if positive and number < 1:
        raise APIError(400, f"{name} must be a positive integer")
    return number


def operation_id(form) -> int:
    try:
        return integer(required(form, "id"), "id", positive=True)
    except APIError as error:
        raise APIError(400, "id must be a positive integer") from error


def pagination(request: Request) -> tuple[int, int]:
    def read(name: str, default: int) -> int:
        try:
            return integer(request.query_params.get(name, str(default)), name)
        except APIError:
            return default

    page = min(max(1, read("page", 1)), 10**12)
    size = read("pageSize", 20)
    return page, min(size, 100) if size > 0 else 20


def _secret() -> bytes:
    return (os.getenv("AUTH_SECRET") or "development-only-secret-change-me").encode()


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def issue_token(user_id: int) -> str:
    payload = f"{user_id}.{int(time.time()) + 86400}".encode()
    signature = hmac.digest(_secret(), payload, hashlib.sha256)
    return f"{_encode(payload)}.{_encode(signature)}"


def current_user(request: Request) -> int:
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        try:
            encoded, signature = header[7:].strip().split(".")
            payload = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
            expected = _encode(hmac.digest(_secret(), payload, hashlib.sha256))
            if hmac.compare_digest(expected, signature):
                user_id, expires = map(int, payload.decode("ascii").split("."))
                if 0 < user_id < 2**63 and int(time.time()) < expires:
                    return user_id
        except (ValueError, TypeError, binascii.Error):
            pass
    raise APIError(401, "authorization required")


AuthenticatedUser = Annotated[int, Depends(current_user)]


class RequestMiddleware:
    """Enforce the body limit on both declared-length and chunked requests."""
    def __init__(self, app):
        self.app = app
        try:
            limit = int(os.getenv("MAX_REQUEST_BODY_BYTES", "1048576"))
        except ValueError:
            limit = 0
        self.limit = limit if limit > 0 else 1048576

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        supplied_id = request.headers.get("X-Request-ID", "")
        request_id = supplied_id if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", supplied_id) else uuid.uuid4().hex
        started = time.monotonic()
        status = 500

        async def send_with_headers(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [
                    *message.get("headers", []),
                    (b"x-request-id", request_id.encode()),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"strict-origin-when-cross-origin"),
                    (b"content-security-policy", b"default-src 'self'; img-src 'self' https: http: data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'"),
                ]
            await send(message)

        try:
            if scope["method"] in {"POST", "PUT", "PATCH", "DELETE"}:
                body = bytearray()
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > self.limit:
                        await failure(413, "request body too large")(scope, receive, send_with_headers)
                        return
                    body.extend(chunk)
                    if not message.get("more_body"):
                        break

                delivered = False

                async def replay_body():
                    nonlocal delivered
                    if delivered:
                        return await receive()
                    delivered = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}

                await self.app(scope, replay_body, send_with_headers)
            else:
                await self.app(scope, receive, send_with_headers)
        finally:
            logger.info("request_id=%s method=%s path=%s status=%s latency_ms=%.1f",
                        request_id, scope["method"], scope["path"], status, (time.monotonic() - started) * 1000)
