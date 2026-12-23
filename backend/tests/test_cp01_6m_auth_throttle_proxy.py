"""CP-01.6M Phase 4, 5, & 6 tests:
- Atomic pre-hash check-and-reserve login throttling under concurrent bursts
- Constant-work dummy PBKDF2 verification for unknown & reserved accounts
- Fail-closed trusted proxy configuration & IPv4/IPv6 hop extraction matrix
"""
from __future__ import annotations

import pathlib
import threading
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app import auth as auth_module
from app.config import get_settings
from app.login_throttle import (
    get_login_throttle,
    is_https_request,
    is_trusted_proxy_peer,
    reset_login_throttle,
    resolve_client_ip,
)
from app.main import app
from app.persistence import db as pdb

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _setup_auth_env(
    monkeypatch,
    tmp_path,
    *,
    ip_limit: str = "10",
    acct_limit: str = "5",
    window: str = "300",
    backoff_base: str = "30",
    max_keys: str = "1000",
):
    db_file = tmp_path / "auth_m.db"
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "false")
    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "art_m"))
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_ALLOW_REGISTRATION", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "test-secret-key-at-least-32-chars-long")
    monkeypatch.setenv("AUTH_LOGIN_IP_LIMIT", ip_limit)
    monkeypatch.setenv("AUTH_LOGIN_ACCOUNT_LIMIT", acct_limit)
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_SECONDS", window)
    monkeypatch.setenv("AUTH_LOGIN_BACKOFF_BASE_SECONDS", backoff_base)
    monkeypatch.setenv("AUTH_LOGIN_BACKOFF_MAX_SECONDS", "120")
    monkeypatch.setenv("AUTH_LOGIN_MAX_TRACKED_KEYS", max_keys)
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "")
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.init_db()
    reset_login_throttle()


def _make_fake_request(
    peer_host: str,
    *,
    xff: str | None = None,
    xfp: str | None = None,
    scheme: str = "http",
):
    headers: dict[str, str] = {}
    if xff is not None:
        headers["x-forwarded-for"] = xff
    if xfp is not None:
        headers["x-forwarded-proto"] = xfp
    return SimpleNamespace(
        client=SimpleNamespace(host=peer_host),
        headers=headers,
        url=SimpleNamespace(scheme=scheme),
    )


def test_concurrent_same_account_burst_strictly_bounded_before_hashing(monkeypatch, tmp_path):
    _setup_auth_env(monkeypatch, tmp_path, ip_limit="100", acct_limit="5", backoff_base="20")
    client = TestClient(app)
    assert (
        client.post("/api/auth/register", json={"username": "target_user", "password": "StrongPass123!"}).status_code
        == 200
    )

    auth_calls = 0
    auth_lock = threading.Lock()
    orig_auth = auth_module.authenticate

    def slow_authenticate(username: str, password: str) -> bool:
        nonlocal auth_calls
        # Lock must NOT be held across password hashing (otherwise status checks / other ops would stall).
        assert not get_login_throttle()._lock.locked()  # noqa: SLF001
        with auth_lock:
            auth_calls += 1
        time.sleep(0.06)
        return orig_auth(username, password)

    monkeypatch.setattr(auth_module, "authenticate", slow_authenticate)

    n_threads = 30
    barrier = threading.Barrier(n_threads)
    statuses: list[int] = []
    res_lock = threading.Lock()

    def worker():
        local_client = TestClient(app)
        barrier.wait()
        r = local_client.post("/api/auth/login", json={"username": "target_user", "password": "wrong"})
        with res_lock:
            statuses.append(r.status_code)

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert statuses.count(401) == 5
    assert statuses.count(429) == 25
    assert auth_calls == 5
    # /health stays fast and unaffected while target_user is throttled
    assert client.get("/health").status_code == 200


def test_concurrent_same_ip_and_multi_ip_account_throttling_and_bounded_keys(monkeypatch, tmp_path):
    _setup_auth_env(
        monkeypatch,
        tmp_path,
        ip_limit="4",
        acct_limit="5",
        window="2",
        backoff_base="1",
        max_keys="20",
    )
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "testclient,127.0.0.1")
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    get_settings.cache_clear()

    # Fast no-op delay so 20 threads hit exact reservation boundary reliably
    n_threads = 20
    barrier = threading.Barrier(n_threads)
    statuses_ip: list[int] = []
    lock = threading.Lock()

    def ip_worker(idx: int):
        c = TestClient(app)
        barrier.wait()
        r = c.post(
            "/api/auth/login",
            json={"username": f"distinct_user_{idx}", "password": "wrong"},
            headers={"X-Forwarded-For": "198.51.100.10"},
        )
        with lock:
            statuses_ip.append(r.status_code)

    threads = [threading.Thread(target=ip_worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert statuses_ip.count(401) == 4
    assert statuses_ip.count(429) == 16

    # Multi-IP brute force against a single account still stops at acct_limit=5
    reset_login_throttle()
    barrier2 = threading.Barrier(15)
    statuses_acct: list[int] = []

    def acct_worker(idx: int):
        c = TestClient(app)
        barrier2.wait()
        r = c.post(
            "/api/auth/login",
            json={"username": "SharedVictim", "password": "wrong"},
            headers={"X-Forwarded-For": f"203.0.113.{10 + idx}"},
        )
        with lock:
            statuses_acct.append(r.status_code)

    threads2 = [threading.Thread(target=acct_worker, args=(i,)) for i in range(15)]
    for t in threads2:
        t.start()
    for t in threads2:
        t.join()

    assert statuses_acct.count(401) == 5
    assert statuses_acct.count(429) == 10

    # Window reset + progressive backoff without concurrent step inflation:
    # Single burst crosses threshold once -> backoff duration starts at backoff_base (1s).
    store = get_login_throttle()
    acct_bucket = store._buckets.get("acct:sharedvictim")  # noqa: SLF001
    assert acct_bucket is not None
    assert acct_bucket.lockout_count == 1

    # Bounded key eviction obeys AUTH_LOGIN_MAX_TRACKED_KEYS=20
    client = TestClient(app)
    for idx in range(40):
        client.post(
            "/api/auth/login",
            json={"username": f"flood_user_{idx}", "password": "wrong"},
            headers={"X-Forwarded-For": f"192.0.2.{10 + idx}"},
        )
    assert len(store._buckets) <= 20  # noqa: SLF001


def test_dummy_password_verify_runs_for_unknown_and_reserved_users(monkeypatch, tmp_path):
    _setup_auth_env(monkeypatch, tmp_path)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_SECRET_KEY", "prod-test-secret-0123456789abcdefgh")
    get_settings.cache_clear()

    verify_calls: list[tuple[str, str]] = []
    orig_verify = auth_module.verify_password

    def spy_verify(password: str, password_hash: str, salt_b64: str) -> bool:
        verify_calls.append((password_hash, salt_b64))
        return orig_verify(password, password_hash, salt_b64)

    monkeypatch.setattr(auth_module, "verify_password", spy_verify)

    # 1) Unknown account runs full PBKDF2 dummy verification
    assert auth_module.authenticate("nonexistent_person", "wrongpass") is False
    # 2) Reserved account runs full PBKDF2 dummy verification
    assert auth_module.authenticate("anonymous", "wrongpass") is False
    assert auth_module.authenticate("system", "wrongpass") is False
    # 3) Demo user in production (when absent) also runs full PBKDF2 dummy verification
    assert auth_module.authenticate("demo", "demo1234") is False

    assert len(verify_calls) == 4
    # Reuses precomputed dummy digest/salt rather than generating fresh hash per request
    assert all(h == auth_module._DUMMY_PASSWORD_HASH and s == auth_module._DUMMY_SALT_B64 for h, s in verify_calls)


def test_proxy_trust_matrix_and_render_yaml_fail_closed(monkeypatch):
    # Direct request without proxy headers enabled -> never trusts XFF or XFP
    s_disabled = SimpleNamespace(trust_proxy_headers=False, trusted_proxy_ips="10.0.0.1", trusted_proxy_hops=1)
    req_spoof = _make_fake_request("198.51.100.5", xff="203.0.113.9", xfp="https")
    assert is_trusted_proxy_peer(req_spoof, s_disabled) is False
    assert resolve_client_ip(req_spoof, s_disabled) == "198.51.100.5"
    assert is_https_request(req_spoof, s_disabled) is False

    # TRUST_PROXY_HEADERS=true WITHOUT TRUSTED_PROXY_IPS -> FAILS CLOSED
    s_empty_allowlist = SimpleNamespace(trust_proxy_headers=True, trusted_proxy_ips="", trusted_proxy_hops=1)
    req_empty = _make_fake_request("10.0.0.5", xff="203.0.113.9", xfp="https")
    assert is_trusted_proxy_peer(req_empty, s_empty_allowlist) is False
    assert resolve_client_ip(req_empty, s_empty_allowlist) == "10.0.0.5"
    assert is_https_request(req_empty, s_empty_allowlist) is False

    # Untrusted peer rejected when allowlist does not include peer
    s_cidr = SimpleNamespace(
        trust_proxy_headers=True,
        trusted_proxy_ips="10.20.0.0/16, 2001:db8:1::/48",
        trusted_proxy_hops=1,
    )
    req_untrusted = _make_fake_request("198.51.100.5", xff="203.0.113.9", xfp="https")
    assert is_trusted_proxy_peer(req_untrusted, s_cidr) is False
    assert resolve_client_ip(req_untrusted, s_cidr) == "198.51.100.5"
    assert is_https_request(req_untrusted, s_cidr) is False

    # Trusted IPv4 proxy peer: rightmost hop extracted, spoofed leftmost ignored
    req_v4 = _make_fake_request("10.20.30.40", xff="1.2.3.4, [2001:0db8::0001]:54321", xfp="https")
    assert is_trusted_proxy_peer(req_v4, s_cidr) is True
    assert resolve_client_ip(req_v4, s_cidr) == "2001:db8::1"
    assert is_https_request(req_v4, s_cidr) is True

    # Trusted IPv6 proxy peer + multi-hop (hops=2)
    s_two_hops = SimpleNamespace(
        trust_proxy_headers=True,
        trusted_proxy_ips="2001:db8:1::/48",
        trusted_proxy_hops=2,
    )
    req_v6 = _make_fake_request("2001:db8:1::9", xff="9.9.9.9, 198.51.100.77, 10.20.0.2", xfp="https")
    assert resolve_client_ip(req_v6, s_two_hops) == "198.51.100.77"

    # Fewer hops than TRUSTED_PROXY_HOPS fails safely back to peer IP (no spoofing via chain[0])
    req_short_chain = _make_fake_request("2001:db8:1::9", xff="198.51.100.77", xfp="https")
    assert resolve_client_ip(req_short_chain, s_two_hops) == "2001:db8:1::9"

    # Malformed proxy hop or invalid hops=0 fails safely back to peer IP
    req_bad_hop = _make_fake_request("2001:db8:1::9", xff="not-an-ip, 10.20.0.2")
    assert resolve_client_ip(req_bad_hop, s_two_hops) == "2001:db8:1::9"
    s_zero_hops = SimpleNamespace(trust_proxy_headers=True, trusted_proxy_ips="2001:db8:1::/48", trusted_proxy_hops=0)
    assert resolve_client_ip(req_v6, s_zero_hops) == "2001:db8:1::9"

    # render.yaml must keep TRUST_PROXY_HEADERS disabled until operator specifies TRUSTED_PROXY_IPS
    render_yaml = (REPO_ROOT / "render.yaml").read_text(encoding="utf-8")
    assert 'TRUST_PROXY_HEADERS\n        value: "false"' in render_yaml.replace("\r\n", "\n")
