"""CP-01.6L Phase 3, 7, & 8 regression tests:
- IP + account login throttling, sliding window reset, progressive backoff,
  success clearing, uniform anti-enumeration 429s, spoofed XFF rejection,
  trusted-proxy rightmost XFF extraction, and /health isolation.
- Proxy-aware HTTPS-only HSTS emission in production mode.
- Render persistent disk bootstrap completion marker blocking empty replacement
  even when DATABASE_CREATE_IF_MISSING lingers, plus disk-path mismatch check.
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.config import get_settings
from app.login_throttle import reset_login_throttle
from app.main import app
from app.persistence import db as pdb


def _enable_auth(monkeypatch, *, ip_limit="10", acct_limit="5", window="300", backoff_base="30"):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_ALLOW_REGISTRATION", "true")
    monkeypatch.setenv("AUTH_LOGIN_IP_LIMIT", str(ip_limit))
    monkeypatch.setenv("AUTH_LOGIN_ACCOUNT_LIMIT", str(acct_limit))
    monkeypatch.setenv("AUTH_LOGIN_WINDOW_SECONDS", str(window))
    monkeypatch.setenv("AUTH_LOGIN_BACKOFF_BASE_SECONDS", str(backoff_base))
    monkeypatch.setenv("AUTH_LOGIN_BACKOFF_MAX_SECONDS", "120")
    get_settings.cache_clear()
    reset_login_throttle()


def test_login_account_throttle_triggers_429_and_resets_on_success_or_window(monkeypatch):
    _enable_auth(monkeypatch, ip_limit="50", acct_limit="3", window="1", backoff_base="1")
    clock = [1000.0]  # the test moves the time itself: on a busy computer three password checks take longer than the window
    monkeypatch.setattr("app.login_throttle.time", SimpleNamespace(monotonic=lambda: clock[0]))
    client = TestClient(app)

    # 3 failed attempts allowed -> 401
    for _ in range(3):
        r = client.post("/api/auth/login", json={"username": "DemoUser ", "password": "wrong"})
        assert r.status_code == 401

    # 4th attempt (even with case variation) -> 429 + Retry-After, and /health remains unaffected
    r4 = client.post("/api/auth/login", json={"username": "demouser", "password": "wrong"})
    assert r4.status_code == 429
    assert int(r4.headers["retry-after"]) >= 1
    assert client.get("/health").status_code == 200

    # Nonexistent account triggers identical 429 status & message after threshold (no enumeration)
    for _ in range(3):
        r_no = client.post("/api/auth/login", json={"username": "ghost_acct", "password": "wrong"})
        assert r_no.status_code == 401
    r_no_4 = client.post("/api/auth/login", json={"username": "ghost_acct", "password": "wrong"})
    assert r_no_4.status_code == 429
    assert r_no_4.json()["detail"] == r4.json()["detail"]

    # After lockout/window expires, a valid login clears the account bucket
    clock[0] += 1.15
    reg = client.post("/api/auth/register", json={"username": "alice_clean", "password": "Password123!"})
    assert reg.status_code == 200

    for _ in range(2):
        assert client.post("/api/auth/login", json={"username": "alice_clean", "password": "wrong"}).status_code == 401
    ok = client.post("/api/auth/login", json={"username": "alice_clean", "password": "Password123!"})
    assert ok.status_code == 200

    # Because success cleared account bucket, 3 fresh failures are again allowed before 429
    for _ in range(3):
        assert client.post("/api/auth/login", json={"username": "alice_clean", "password": "wrong"}).status_code == 401
    assert client.post("/api/auth/login", json={"username": "alice_clean", "password": "wrong"}).status_code == 429


def test_login_ip_throttle_ignores_spoofed_xff_unless_trusted_proxy(monkeypatch):
    _enable_auth(monkeypatch, ip_limit="3", acct_limit="50", window="60", backoff_base="30")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")
    get_settings.cache_clear()
    client = TestClient(app)

    # Attacker spoofs different X-Forwarded-For values; untrusted peer must NOT bypass IP limit
    for idx in range(3):
        r = client.post(
            "/api/auth/login",
            json={"username": f"u{idx}", "password": "wrong"},
            headers={"X-Forwarded-For": f"203.0.113.{10 + idx}"},
        )
        assert r.status_code == 401

    r_blocked = client.post(
        "/api/auth/login",
        json={"username": "u99", "password": "wrong"},
        headers={"X-Forwarded-For": "203.0.113.200"},
    )
    assert r_blocked.status_code == 429
    assert int(r_blocked.headers["retry-after"]) >= 1

    # Now enable trusted proxy mode with 1 trusted proxy hop
    reset_login_throttle()
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "1")
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "testclient,127.0.0.1")
    get_settings.cache_clear()

    # Rightmost proxy-added hop stays fixed ("198.51.100.77"), attacker prepends spoofed left hop -> still throttled together
    for idx in range(3):
        r = client.post(
            "/api/auth/login",
            json={"username": f"v{idx}", "password": "wrong"},
            headers={"X-Forwarded-For": f"10.0.0.{idx}, 198.51.100.77"},
        )
        assert r.status_code == 401

    r_same_real_ip = client.post(
        "/api/auth/login",
        json={"username": "v99", "password": "wrong"},
        headers={"X-Forwarded-For": "8.8.8.8, 198.51.100.77"},
    )
    assert r_same_real_ip.status_code == 429

    # Different proxy-verified rightmost client IP still gets its own bucket
    r_other_ip = client.post(
        "/api/auth/login",
        json={"username": "v99", "password": "wrong"},
        headers={"X-Forwarded-For": "8.8.8.8, 198.51.100.88"},
    )
    assert r_other_ip.status_code == 401


def test_hsts_only_emitted_for_real_or_trusted_proxy_https(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "a" * 32)
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")
    get_settings.cache_clear()

    client = TestClient(app)
    # Plain HTTP + spoofed X-Forwarded-Proto when proxy headers not trusted -> NO HSTS
    r_plain = client.get("/health", headers={"X-Forwarded-Proto": "https"})
    assert r_plain.status_code == 200
    assert "strict-transport-security" not in r_plain.headers

    # Trusted proxy with explicit peer allowlist and X-Forwarded-Proto: https -> emits HSTS
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "testclient,127.0.0.1")
    get_settings.cache_clear()
    r_https = client.get("/health", headers={"X-Forwarded-Proto": "https"})
    assert r_https.status_code == 200
    assert "max-age=31536000" in r_https.headers["strict-transport-security"]


def test_persistent_bootstrap_marker_blocks_recreation_and_detects_path_mismatch(monkeypatch, tmp_path):
    disk_dir = tmp_path / "var_data"
    disk_dir.mkdir()
    db_path = disk_dir / "app.db"
    marker_path = disk_dir / ".app.db.bootstrap.json"

    # Boot 1: deliberate first-time creation writes DB + persistent marker
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "true")
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.setenv("DATABASE_CREATE_IF_MISSING", str(db_path))
    monkeypatch.delenv("DATABASE_CREATE_TARGET_PATH", raising=False)
    get_settings.cache_clear()
    pdb.reset_schema_cache()

    pdb.init_db(allow_create=True)
    assert db_path.is_file()
    assert marker_path.is_file()
    marker_data = json.loads(marker_path.read_text(encoding="utf-8"))
    assert marker_data["database_basename"] == "app.db"

    # Simulate DB accidentally vanishing while lingering DATABASE_CREATE_IF_MISSING remains set
    for suffix in ("", "-wal", "-shm"):
        p = disk_dir / f"app.db{suffix}"
        if p.exists():
            p.unlink()
    pdb.reset_schema_cache()

    refused = False
    try:
        pdb.init_db(allow_create=True)
    except pdb.PersistenceError as exc:
        refused = True
        assert exc.category == "database_missing"
    assert refused is True
    assert not db_path.exists()

    # Boolean lingering flag at a sibling path on same already-bootstrapped disk must also refuse
    other_db = disk_dir / "wrong_mount.db"
    monkeypatch.setenv("DATABASE_PATH", str(other_db))
    monkeypatch.setenv("DATABASE_CREATE_IF_MISSING", "true")
    get_settings.cache_clear()
    pdb.reset_schema_cache()

    refused_mismatch = False
    try:
        pdb.init_db(allow_create=True)
    except pdb.PersistenceError as exc:
        refused_mismatch = True
        assert exc.category == "invalid_database_path"
    assert refused_mismatch is True
    assert not other_db.exists()

    # Moved/mismatched marker alongside another DB triggers mismatch refusal
    other_marker = disk_dir / ".moved.db.bootstrap.json"
    other_marker.write_text(
        json.dumps({"version": 1, "database_path_norm": "/var/data/original.db", "database_basename": "moved.db"}),
        encoding="utf-8",
    )
    moved_db = disk_dir / "moved.db"
    sqlite3.connect(moved_db).close()
    monkeypatch.setenv("DATABASE_PATH", str(moved_db))
    monkeypatch.setenv("DATABASE_CREATE_IF_MISSING", "false")
    get_settings.cache_clear()
    pdb.reset_schema_cache()

    refused_bad_marker = False
    try:
        pdb.init_db(allow_create=False)
    except pdb.PersistenceError as exc:
        refused_bad_marker = True
        assert exc.category == "invalid_database_path"
    assert refused_bad_marker is True
