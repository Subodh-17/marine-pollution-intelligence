"""IP + account login throttling with proxy-aware client IP resolution.

Scope note:
This throttle store is intentionally process-local in-memory state aligned with a
single-worker deployment (`uvicorn ... --workers 1`, matching `render.yaml`).
Multi-worker deployments must enforce login throttling in shared external state
(e.g., PostgreSQL or Redis) so limits cannot be multiplied across workers.
"""

from __future__ import annotations

import ipaddress
import math
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException, Request


def _parse_forwarded_ip(raw_token: str) -> str | None:
    """Normalize and validate an IPv4 or IPv6 literal, stripping optional brackets/ports."""
    token = raw_token.strip().strip('"').strip("'")
    if not token:
        return None
    if token.startswith("["):
        end_bracket = token.find("]")
        if end_bracket <= 1:
            return None
        token = token[1:end_bracket]
    elif token.count(":") == 1 and "." in token:
        token = token.split(":", 1)[0]
    if "%" in token:
        token = token.split("%", 1)[0]
    try:
        return str(ipaddress.ip_address(token))
    except ValueError:
        return None


def _parse_trusted_networks(raw_ips: str | None) -> list[ipaddress._BaseNetwork]:
    nets: list[ipaddress._BaseNetwork] = []
    if not raw_ips:
        return nets
    for token in str(raw_ips).split(","):
        candidate = token.strip()
        if not candidate:
            continue
        try:
            if "/" in candidate:
                nets.append(ipaddress.ip_network(candidate, strict=False))
            else:
                addr = ipaddress.ip_address(candidate)
                prefix = 32 if addr.version == 4 else 128
                nets.append(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))
        except ValueError:
            continue
    return nets


def is_trusted_proxy_peer(request: Request, settings: Any) -> bool:
    """Fail-closed proxy peer check: requires TRUST_PROXY_HEADERS=true and a non-empty TRUSTED_PROXY_IPS allowlist."""
    if not bool(getattr(settings, "trust_proxy_headers", False)):
        return False
    raw_allowlist = str(getattr(settings, "trusted_proxy_ips", "") or "").strip()
    if not raw_allowlist:
        return False
    peer_host = request.client.host if request.client and request.client.host else ""
    if not peer_host:
        return False
    allowed_tokens = {tok.strip() for tok in raw_allowlist.split(",") if tok.strip()}
    if not allowed_tokens:
        return False
    normalized_peer = _parse_forwarded_ip(peer_host)
    if normalized_peer is None:
        # Allow synthetic ASGI test client hosts (e.g. "testclient") only when explicitly allowlisted.
        return peer_host in allowed_tokens
    peer_addr = ipaddress.ip_address(normalized_peer)
    return any(peer_addr in net for net in _parse_trusted_networks(raw_allowlist))


def resolve_client_ip(request: Request, settings: Any) -> str:
    """Resolve client IP from X-Forwarded-For only when the peer is trusted and hops validate."""
    raw_peer = request.client.host if request.client and request.client.host else "unknown"
    peer_host = _parse_forwarded_ip(raw_peer) or raw_peer
    if not is_trusted_proxy_peer(request, settings):
        return peer_host

    xff = request.headers.get("x-forwarded-for", "")
    if not xff:
        return peer_host

    raw_hops_val = getattr(settings, "trusted_proxy_hops", 1)
    hops = 1 if raw_hops_val is None else int(raw_hops_val)
    if hops < 1:
        return peer_host

    chain = [part.strip() for part in xff.split(",") if part.strip()]
    if len(chain) < hops:
        return peer_host

    for proxy_entry in chain[-hops:]:
        if _parse_forwarded_ip(proxy_entry) is None:
            return peer_host

    candidate = _parse_forwarded_ip(chain[-hops])
    return candidate if candidate is not None else peer_host


def is_https_request(request: Request, settings: Any) -> bool:
    """Return True only for direct TLS requests or verified trusted proxy HTTPS termination."""
    if request.url.scheme.lower() == "https":
        return True
    if is_trusted_proxy_peer(request, settings):
        proto_header = request.headers.get("x-forwarded-proto", "")
        first_proto = proto_header.split(",")[0].strip().lower()
        return first_proto == "https"
    return False


@dataclass
class _ThrottleBucket:
    failures: deque[float] = field(default_factory=deque)
    blocked_until: float = 0.0
    lockout_count: int = 0
    last_seen: float = 0.0


@dataclass(frozen=True)
class LoginAttemptReservation:
    ip_key: str
    acct_key: str | None
    ts: float


def _throttle_limits(settings: Any) -> tuple[int, int, int, int, int, int]:
    window_seconds = max(1, int(getattr(settings, "auth_login_window_seconds", 300) or 300))
    ip_limit = max(1, int(getattr(settings, "auth_login_ip_limit", 10) or 10))
    acct_limit = max(1, int(getattr(settings, "auth_login_account_limit", 5) or 5))
    backoff_base = max(1, int(getattr(settings, "auth_login_backoff_base_seconds", 30) or 30))
    backoff_max = max(backoff_base, int(getattr(settings, "auth_login_backoff_max_seconds", 900) or 900))
    max_keys = max(16, int(getattr(settings, "auth_login_max_tracked_keys", 10000) or 10000))
    return window_seconds, ip_limit, acct_limit, backoff_base, backoff_max, max_keys


class LoginThrottleStore:
    """Thread-safe bounded sliding-window + progressive-backoff throttle."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, _ThrottleBucket] = OrderedDict()

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()

    def _prune_locked(self, now: float, window_seconds: int, max_keys: int) -> None:
        stale_keys = [
            key
            for key, bucket in self._buckets.items()
            if bucket.blocked_until <= now
            and (not bucket.failures or (now - bucket.failures[-1]) > window_seconds)
            and (now - bucket.last_seen) > window_seconds
        ]
        for key in stale_keys:
            self._buckets.pop(key, None)
        while len(self._buckets) > max_keys:
            self._buckets.popitem(last=False)

    def _trim_bucket(self, bucket: _ThrottleBucket, now: float, window_seconds: int) -> None:
        cutoff = now - window_seconds
        while bucket.failures and bucket.failures[0] <= cutoff:
            bucket.failures.popleft()

    def _keys(self, client_ip: str, username: str) -> tuple[str, str | None]:
        norm_ip = (client_ip or "unknown").strip() or "unknown"
        norm_user = (username or "").strip().lower()
        ip_key = f"ip:{norm_ip}"
        acct_key = f"acct:{norm_user}" if norm_user else None
        return ip_key, acct_key

    def _retry_after_for_buckets_locked(
        self,
        *,
        ip_key: str,
        acct_key: str | None,
        ip_limit: int,
        acct_limit: int,
        ts: float,
        window_seconds: int,
    ) -> int:
        retry_after = 0
        for key, limit in ((ip_key, ip_limit), (acct_key, acct_limit)):
            if key is None:
                continue
            bucket = self._buckets.get(key)
            if bucket is None:
                continue
            self._buckets.move_to_end(key)
            self._trim_bucket(bucket, ts, window_seconds)
            if bucket.blocked_until > ts:
                retry_after = max(retry_after, int(math.ceil(bucket.blocked_until - ts)))
            elif len(bucket.failures) >= limit:
                oldest_expiry = (bucket.failures[0] + window_seconds) - ts
                retry_after = max(retry_after, max(1, int(math.ceil(oldest_expiry))))
        return retry_after

    def check_allowed(
        self,
        *,
        client_ip: str,
        username: str,
        settings: Any,
        now: float | None = None,
    ) -> int:
        """Return 0 if allowed, otherwise positive Retry-After seconds."""
        ts = time.monotonic() if now is None else now
        window_seconds, ip_limit, acct_limit, _, _, max_keys = _throttle_limits(settings)
        ip_key, acct_key = self._keys(client_ip, username)
        with self._lock:
            self._prune_locked(ts, window_seconds, max_keys)
            return self._retry_after_for_buckets_locked(
                ip_key=ip_key,
                acct_key=acct_key,
                ip_limit=ip_limit,
                acct_limit=acct_limit,
                ts=ts,
                window_seconds=window_seconds,
            )

    def reserve_attempt(
        self,
        *,
        client_ip: str,
        username: str,
        settings: Any,
        now: float | None = None,
    ) -> tuple[int, LoginAttemptReservation | None]:
        """Atomically check throttle buckets and reserve a login-attempt slot before hashing."""
        ts = time.monotonic() if now is None else now
        window_seconds, ip_limit, acct_limit, _, _, max_keys = _throttle_limits(settings)
        ip_key, acct_key = self._keys(client_ip, username)
        with self._lock:
            self._prune_locked(ts, window_seconds, max_keys)
            retry_after = self._retry_after_for_buckets_locked(
                ip_key=ip_key,
                acct_key=acct_key,
                ip_limit=ip_limit,
                acct_limit=acct_limit,
                ts=ts,
                window_seconds=window_seconds,
            )
            if retry_after > 0:
                return retry_after, None

            for key in (ip_key, acct_key):
                if key is None:
                    continue
                bucket = self._buckets.get(key)
                if bucket is None:
                    bucket = _ThrottleBucket()
                    self._buckets[key] = bucket
                else:
                    self._buckets.move_to_end(key)
                self._trim_bucket(bucket, ts, window_seconds)
                bucket.failures.append(ts)
                bucket.last_seen = ts
            while len(self._buckets) > max_keys:
                self._buckets.popitem(last=False)
            return 0, LoginAttemptReservation(ip_key=ip_key, acct_key=acct_key, ts=ts)

    def _apply_backoff_if_threshold_locked(
        self,
        *,
        bucket: _ThrottleBucket,
        limit: int,
        ts: float,
        backoff_base: int,
        backoff_max: int,
    ) -> int:
        if len(bucket.failures) < limit:
            return 0
        if bucket.blocked_until <= ts:
            duration = min(backoff_max, backoff_base * (2 ** min(bucket.lockout_count, 10)))
            bucket.blocked_until = max(bucket.blocked_until, ts + duration)
            bucket.lockout_count += 1
        return max(1, int(math.ceil(bucket.blocked_until - ts)))

    def finalize_failure(
        self,
        *,
        reservation: LoginAttemptReservation,
        settings: Any,
        now: float | None = None,
    ) -> int:
        """Apply progressive backoff if a reserved attempt failed at or beyond the bucket limit."""
        ts = time.monotonic() if now is None else now
        window_seconds, ip_limit, acct_limit, backoff_base, backoff_max, _ = _throttle_limits(settings)
        with self._lock:
            max_retry = 0
            for key, limit in ((reservation.ip_key, ip_limit), (reservation.acct_key, acct_limit)):
                if key is None:
                    continue
                bucket = self._buckets.get(key)
                if bucket is None:
                    continue
                self._buckets.move_to_end(key)
                self._trim_bucket(bucket, ts, window_seconds)
                bucket.last_seen = ts
                max_retry = max(
                    max_retry,
                    self._apply_backoff_if_threshold_locked(
                        bucket=bucket,
                        limit=limit,
                        ts=ts,
                        backoff_base=backoff_base,
                        backoff_max=backoff_max,
                    ),
                )
            return max_retry

    def record_failure(
        self,
        *,
        client_ip: str,
        username: str,
        settings: Any,
        now: float | None = None,
    ) -> int:
        """Record a failed login attempt directly (kept for unit callers)."""
        ts = time.monotonic() if now is None else now
        window_seconds, ip_limit, acct_limit, backoff_base, backoff_max, max_keys = _throttle_limits(settings)
        ip_key, acct_key = self._keys(client_ip, username)
        with self._lock:
            self._prune_locked(ts, window_seconds, max_keys)
            max_retry = 0
            for key, limit in ((ip_key, ip_limit), (acct_key, acct_limit)):
                if key is None:
                    continue
                bucket = self._buckets.get(key)
                if bucket is None:
                    bucket = _ThrottleBucket()
                    self._buckets[key] = bucket
                else:
                    self._buckets.move_to_end(key)
                self._trim_bucket(bucket, ts, window_seconds)
                bucket.failures.append(ts)
                bucket.last_seen = ts
                max_retry = max(
                    max_retry,
                    self._apply_backoff_if_threshold_locked(
                        bucket=bucket,
                        limit=limit,
                        ts=ts,
                        backoff_base=backoff_base,
                        backoff_max=backoff_max,
                    ),
                )
            while len(self._buckets) > max_keys:
                self._buckets.popitem(last=False)
            return max_retry

    def release_reservation(self, reservation: LoginAttemptReservation) -> None:
        """Remove a tentatively reserved slot (e.g. when authentication errors unexpectedly)."""
        with self._lock:
            for key in (reservation.ip_key, reservation.acct_key):
                if key is None:
                    continue
                bucket = self._buckets.get(key)
                if bucket is None:
                    continue
                try:
                    bucket.failures.remove(reservation.ts)
                except ValueError:
                    pass

    def record_success(
        self,
        *,
        client_ip: str = "",
        username: str = "",
        reservation: LoginAttemptReservation | None = None,
    ) -> None:
        """Clear per-account throttle state and release any in-flight IP slot after valid login."""
        if reservation is not None:
            ip_key = reservation.ip_key
            acct_key = reservation.acct_key
        else:
            ip_key, acct_key = self._keys(client_ip, username)
        with self._lock:
            if acct_key is not None:
                self._buckets.pop(acct_key, None)
            if reservation is not None:
                ip_bucket = self._buckets.get(ip_key)
                if ip_bucket is not None:
                    try:
                        ip_bucket.failures.remove(reservation.ts)
                    except ValueError:
                        pass


_STORE = LoginThrottleStore()


def get_login_throttle() -> LoginThrottleStore:
    return _STORE


def reset_login_throttle() -> None:
    _STORE.clear()


def reserve_login_attempt(
    *,
    client_ip: str,
    username: str,
    settings: Any,
    now: float | None = None,
) -> LoginAttemptReservation:
    """Atomically reserve an authentication slot or raise HTTP 429 with Retry-After."""
    retry_after, reservation = _STORE.reserve_attempt(
        client_ip=client_ip,
        username=username,
        settings=settings,
        now=now,
    )
    if retry_after > 0 or reservation is None:
        raise HTTPException(
            status_code=429,
            detail="Too many failed login attempts. Try again later.",
            headers={"Retry-After": str(max(1, retry_after))},
        )
    return reservation


def enforce_login_allowed(*, client_ip: str, username: str, settings: Any, now: float | None = None) -> None:
    """Raise HTTP 429 with Retry-After when login throttling triggers."""
    retry_after = _STORE.check_allowed(
        client_ip=client_ip,
        username=username,
        settings=settings,
        now=now,
    )
    if retry_after > 0:
        raise HTTPException(
            status_code=429,
            detail="Too many failed login attempts. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )
