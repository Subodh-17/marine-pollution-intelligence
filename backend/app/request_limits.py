"""Refuses request bodies that are too large before they are read, parsed or written to disk."""

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from app.config import get_settings

MAX_JSON_BYTES = 1024 * 1024
_MULTIPART_OVERHEAD_BYTES = (
    64 * 1024
)  # boundaries and part headers around the file itself
_UPLOAD_PATHS = frozenset({"/api/satellite/upload", "/api/ais/upload"})


def _parse_content_length(headers) -> tuple[int | None, bool]:
    """Return (length, is_valid). Rejects conflicting duplicate or malformed Content-Length headers."""
    values = [v.strip() for k, v in headers if k.lower() == b"content-length"]
    if not values:
        return None, True
    parsed: list[int] = []
    for raw in values:
        if not raw.isdigit():
            return None, False
        parsed.append(int(raw))
    if len(set(parsed)) > 1:
        return None, False
    return parsed[0], True


class RequestSizeLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        norm_path = (scope.get("path") or "").rstrip("/")
        if norm_path in _UPLOAD_PATHS or norm_path.endswith("/upload"):
            settings = get_settings()
            limit = settings.max_upload_size_bytes + _MULTIPART_OVERHEAD_BYTES
            detail = f"Uploaded file exceeds the maximum allowed size of {settings.max_upload_size_mb:.0f} MB."
        else:
            limit, detail = MAX_JSON_BYTES, "The request is too large."

        declared, valid = _parse_content_length(scope.get("headers") or ())
        if not valid:
            response = JSONResponse(
                {
                    "detail": "Invalid or conflicting Content-Length header.",
                    "code": "HTTP_400",
                },
                status_code=400,
            )
            return await response(scope, receive, send)
        if declared is not None and declared > limit:
            response = JSONResponse(
                {"detail": detail, "code": "HTTP_413"}, status_code=413
            )
            return await response(scope, receive, send)

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise HTTPException(413, detail)
            return message

        await self.app(scope, limited_receive, send)
