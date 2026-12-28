"""HTTP security, client-text sanitization, and bounded rate limiting helpers."""
from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict, deque

from fastapi import HTTPException, Request
from fastapi.responses import Response

from app.login_throttle import is_https_request

_HOST_PATH_RE = re.compile(
    r"""(?:[A-Za-z]:\\[^\s'"\]\)]+|/(?:var|home|Users|app|opt|etc|tmp|mnt|srv|root|usr)/[^\s'"\]\)]*)"""
)


def sanitize_client_text(text: str | None) -> str | None:
    if not isinstance(text, str):
        return text
    return _HOST_PATH_RE.sub("[redacted-path]", text)


def sanitize_error_list(items) -> list[str]:
    if not isinstance(items, list):
        return []
    return [sanitize_client_text(str(x)) or "" for x in items]


def is_origin_allowed(origin: str, live_settings) -> bool:
    if not origin:
        return False
    low = origin.strip().lower()
    if live_settings.app_env == "production" and (
        "://localhost" in low or "://127.0.0.1" in low or "://[::1]" in low
    ):
        return False
    allowed = tuple(live_settings.cors_allowed_origins)
    return "*" in allowed or origin in allowed


def apply_security_headers(response: Response, live_settings, request: Request) -> None:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    )
    if is_https_request(request, live_settings):
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=31536000; includeSubDomains",
        )


class BoundedSlidingWindowLimiter:
    """Process-local bounded sliding-window rate limiter, keyed on the signed-in user or else the IP address."""

    def __init__(self, max_requests: int, window_seconds: float, max_keys: int = 4096):
        self._max_requests = max_requests
        self._window = window_seconds
        self._max_keys = max_keys
        self._lock = threading.Lock()
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def check(self, key: str, label: str) -> None:
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            bucket = self._hits.get(key)
            if bucket is not None:
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
                if not bucket:
                    del self._hits[key]
                    bucket = None
            if bucket is not None and len(bucket) >= self._max_requests:
                retry_after = max(1, int(self._window - (now - bucket[0]) + 0.999))
                self._hits.move_to_end(key)
                raise HTTPException(
                    429,
                    f"Rate limit exceeded for {label}; retry after {retry_after}s.",
                    headers={"Retry-After": str(retry_after)},
                )
            if bucket is None:
                # Prune expired keys first before evicting the oldest active entry.
                if len(self._hits) >= self._max_keys:
                    stale = [k for k, dq in self._hits.items() if not dq or dq[-1] <= cutoff]
                    for k in stale:
                        del self._hits[k]
                while len(self._hits) >= self._max_keys:
                    self._hits.popitem(last=False)
                bucket = deque()
                self._hits[key] = bucket
            bucket.append(now)
            self._hits.move_to_end(key)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
