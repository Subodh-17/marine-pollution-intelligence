"""
CP-01.2 Remediation Regression Tests:
  ADV-F1: Fail-closed malformed/partial reference data in collect_persisted_artifact_refs
  ADV-F2: Lock-serialized reference collection eliminating TOCTOU race at grace_seconds=0
  ADV-F3: Bounded metadata_cached healthcheck strategy on /ready & /api/command-center
  ADV-F4: Optional vs mandatory DB commit failure consistency (no dead 404 URLs)
  ADV-F6: Symlink confinement rejection (mocked cross-platform + real if permitted)
  ADV-F7: Fixed 1-byte .retention.lock (no unbounded append)
  ADV-F8: Strict PNG chunk CRC + IEND EOF (reject trailing garbage bytes)
  ADV-F9: Whitespace-only ARTIFACTS_DIR treated as unset
  ADV-F10: Unique non-colliding compaction .bak paths within 1 second
  Phase C: Backend auth enforcement (Bearer required, expired/unauthorized/query-token rejected)

All tests use isolated tmp_path SQLite DBs and artifact dirs; backend/data/app.db is never touched.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sqlite3
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.auth import _sign, create_access_token
from app.config import get_settings
from app.investigation.orchestrator import _STORE, run_investigation
from app.main import app
from app.persistence import artifacts, compact_artifacts
from app.persistence import db as pdb
from app.satellite.visualization import render_grayscale


@pytest.fixture(autouse=True)
def _clean():
    _STORE.clear()
    artifacts.invalidate_artifact_health_cache()
    yield
    _STORE.clear()
    artifacts.invalidate_artifact_health_cache()
    get_settings.cache_clear()
    pdb.reset_schema_cache()


def _valid_png(seed: int, size: tuple[int, int] = (64, 64)) -> bytes:
    arr = np.random.default_rng(seed).integers(0, 255, size=size, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr, mode="L").save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# ADV-F1: Malformed or partially corrupt reference metadata fails closed
# ---------------------------------------------------------------------------
def test_adv_f1_malformed_and_partial_reference_rows_abort_pruning(monkeypatch):
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_AGE_DAYS", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()

    inv = run_investigation(mode="demo")
    ref_sha = inv.satellite["imagery_artifacts"]["original"]["sha256"]
    blob = artifacts._blob_path(ref_sha)
    old_ts = time.time() - (30 * 86400)
    os.utime(blob, (old_ts, old_ts))
    _STORE.clear()

    # 1. Corrupt truncated JSON string -> must raise PersistenceError & abort prune
    with pdb._connect() as conn:
        raw = conn.execute("SELECT data_json FROM investigations WHERE id = ?", (inv.id,)).fetchone()["data_json"]
        conn.execute("UPDATE investigations SET data_json = ? WHERE id = ?", (raw[:-20], inv.id))

    res1 = artifacts.prune_artifacts(max_age_days=1, grace_seconds=0)
    assert res1["status"] == "ABORTED_REFERENCE_LOOKUP_FAILED"
    assert res1["reason"] == "malformed_legacy_json"
    assert res1["removed"] == 0
    assert os.path.isfile(blob)

    # 2. Syntactically valid JSON with partially corrupt `imagery_artifacts` (invalid sha256)
    corrupt_partial = json.loads(raw)
    corrupt_partial["satellite"]["imagery_artifacts"]["original"]["sha256"] = "not-a-valid-sha256"
    with pdb._connect() as conn:
        conn.execute("UPDATE investigations SET data_json = ? WHERE id = ?", (json.dumps(corrupt_partial), inv.id))

    res2 = artifacts.prune_artifacts(max_age_days=1, grace_seconds=0)
    assert res2["status"] == "ABORTED_REFERENCE_LOOKUP_FAILED"
    assert res2["reason"] == "malformed_legacy_json"
    assert res2["removed"] == 0
    assert os.path.isfile(blob)


# ---------------------------------------------------------------------------
# ADV-F2: Lock-serialized reference collection eliminates TOCTOU at grace=0
# ---------------------------------------------------------------------------
def test_adv_f2_committed_blob_protected_against_toctou_even_at_grace_zero(monkeypatch):
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()

    png_target = _valid_png(811, size=(768, 768))
    target_sha = artifacts.store_png_bytes(png_target)["sha256"]
    artifacts.store_png_bytes(_valid_png(812, size=(768, 768)))
    blob = artifacts._blob_path(target_sha)
    past = time.time() - 60
    os.utime(blob, (past, past))
    _STORE.clear()

    orig_lock = artifacts._acquire_artifact_lock
    injected = {"done": False}

    def lock_with_concurrent_commit(root):
        if not injected["done"]:
            injected["done"] = True
            with pdb._connect() as conn:
                conn.execute(
                    "INSERT INTO investigations VALUES (?, '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
                    (
                        "cp012_raced_inv",
                        json.dumps(
                            {
                                "id": "cp012_raced_inv",
                                "satellite": {
                                    "imagery_artifacts": {
                                        "original": {
                                            "sha256": target_sha,
                                            "bytes": len(png_target),
                                            "url": "/api/spill/cp012_raced_inv/imagery/original",
                                        }
                                    }
                                },
                            }
                        ),
                    ),
                )
        return orig_lock(root)

    monkeypatch.setattr(artifacts, "_acquire_artifact_lock", lock_with_concurrent_commit)
    artifacts.prune_artifacts(max_mb=1, grace_seconds=0)
    # Reference collection ran AFTER acquiring lock -> sees cp012_raced_inv & keeps blob safe!
    assert os.path.isfile(blob)
    assert artifacts.load_png_bytes(target_sha) is not None


# ---------------------------------------------------------------------------
# ADV-F3: Bounded health summary avoids full-store SHA-256 hashing per probe
# ---------------------------------------------------------------------------
def test_adv_f3_bounded_health_strategy_avoids_disk_hashing_and_invalidates_freshly(monkeypatch):
    inv = run_investigation(mode="demo")
    hash_reads = {"n": 0}
    orig_full_hash = artifacts._file_matches_sha256_and_png

    def counted_full_hash(path, expected):
        hash_reads["n"] += 1
        return orig_full_hash(path, expected)

    monkeypatch.setattr(artifacts, "_file_matches_sha256_and_png", counted_full_hash)
    client = TestClient(app)

    r1 = client.get("/ready").json()["checks"]["artifacts"]
    r2 = client.get("/api/command-center").json()["data_sources"]["artifacts"]
    assert r1["status"] == "OK"
    assert r1["integrity_mode"] == "metadata_cached"
    assert r2["integrity_mode"] == "metadata_cached"
    # Zero full-file SHA-256 reads on /ready or /api/command-center!
    assert hash_reads["n"] == 0

    # Corrupt file via missing blob + load trigger -> cache invalidates & /ready reflects DEGRADED_INTEGRITY immediately
    sha = inv.satellite["imagery_artifacts"]["overlay"]["sha256"]
    os.remove(artifacts._blob_path(sha))
    assert artifacts.load_png_bytes(sha) is None
    r3 = client.get("/ready").json()["checks"]["artifacts"]
    assert r3["status"] == "DEGRADED_INTEGRITY"
    # Counts are left out of the public answer; the summary behind it has them.
    assert artifacts.get_artifact_health_summary()["missing_referenced_count"] >= 1


# ---------------------------------------------------------------------------
# ADV-F4: Optional vs mandatory DB insert abort consistency
# ---------------------------------------------------------------------------
def test_adv_f4_optional_db_failure_restores_inline_and_avoids_404_urls(monkeypatch):
    pdb.init_db()
    with pdb._connect() as conn:
        conn.execute(
            "CREATE TRIGGER abort_inv_cp012 BEFORE INSERT ON investigations "
            "BEGIN SELECT RAISE(ABORT, 'simulated write abort'); END;"
        )

    # Optional DB: does not raise, does NOT leak broken /api/spill/{id}/imagery/... URLs
    inv = run_investigation(mode="demo")
    assert inv.persisted is False
    assert inv.id not in _STORE
    assert inv.satellite["original_image"].startswith("data:image/png;base64,")
    assert inv.satellite["processed_image"].startswith("data:image/png;base64,")
    assert inv.satellite["detection_overlay"].startswith("data:image/png;base64,")
    assert "imagery_artifacts" not in inv.satellite

    # Mandatory DB: fails loudly with PersistenceError
    monkeypatch.setenv("DATABASE_MANDATORY", "true")
    get_settings.cache_clear()
    with pytest.raises(pdb.PersistenceError):
        run_investigation(mode="demo")


# ---------------------------------------------------------------------------
# ADV-F6, F7, F8, F9, F10: Symlinks, 1-byte lock, trailing PNG bytes, config, bak
# ---------------------------------------------------------------------------
def test_adv_f6_symlink_rejection_mocked(monkeypatch):
    valid = _valid_png(19)
    sha = hashlib.sha256(valid).hexdigest()

    # Cross-platform deterministic mock verifying symlink check blocks traversal
    monkeypatch.setattr(os.path, "islink", lambda p: str(p).endswith(f"{sha}.png"))
    with pytest.raises(ValueError, match="symlink"):
        artifacts._blob_path(sha)
    assert artifacts.load_png_bytes(sha) is None


def test_adv_f6_real_os_symlink_blocked(tmp_path):
    valid = _valid_png(19)
    sha = hashlib.sha256(valid).hexdigest()
    outside = tmp_path / "outside.png"
    outside.write_bytes(valid)
    target = artifacts._blob_path(sha)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    try:
        os.symlink(str(outside), target)
    except (OSError, NotImplementedError):
        pytest.skip("Host OS requires privilege to create symlinks")

    assert artifacts.load_png_bytes(sha) is None
    audit = artifacts.audit_artifacts()
    assert audit["status"] == "DEGRADED_INTEGRITY"
    assert audit["corrupt_count"] >= 1


def test_adv_f7_lock_file_stays_fixed_one_byte():
    art_dir = get_settings().artifacts_dir
    for i in range(30):
        artifacts.store_png_bytes(_valid_png(200 + i))
        if i % 10 == 0:
            artifacts.prune_artifacts()
    assert os.path.getsize(os.path.join(art_dir, ".retention.lock")) == 1


def test_adv_f8_rejects_trailing_bytes_after_png_iend():
    valid = _valid_png(77)
    trailing = valid + b"TRAILING_GARBAGE_DATA"
    with pytest.raises(ValueError):
        artifacts.store_png_bytes(trailing)
    data_uri = "data:image/png;base64," + base64.b64encode(trailing).decode("ascii")
    assert artifacts.decode_png_data_uri(data_uri) is None


def test_adv_f9_whitespace_artifacts_dir_treated_as_unset(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    monkeypatch.setenv("ARTIFACTS_DIR", "   ")
    get_settings.cache_clear()
    s = get_settings()
    assert s.artifacts_dir_explicit is False
    assert s.artifacts_ephemeral_with_remote_db is True
    assert s.should_decouple_artifacts is False


def test_adv_f10_same_second_compaction_backups_do_not_collide(tmp_path):
    db_file = tmp_path / "bak_uniq.db"
    art_dir = get_settings().artifacts_dir
    conn = sqlite3.connect(db_file)
    conn.executescript(pdb._SCHEMA)
    b64 = render_grayscale(np.random.default_rng(3).uniform(0, 1, size=(64, 64)).astype(np.float32))
    payload = {
        "id": "u_0",
        "created_at": "2026-01-01T00:00:00",
        "mode": "demo",
        "data_sources": {},
        "satellite": {"detector_provenance": "CLASSICAL_DARK_SPOT", "original_image": b64},
        "environment": None,
        "drift": {},
        "ais_summary": {},
        "candidates": [],
        "progress_log": [],
        "config_used": {},
        "processing_time_ms": 1.0,
    }
    conn.execute(
        "INSERT INTO investigations VALUES ('u_0', '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
        (json.dumps(payload),),
    )
    conn.commit()
    conn.close()

    s1 = compact_artifacts.compact_database_imagery(str(db_file), str(art_dir), backup=True)
    # Re-inject inline row quickly and run second backup within same second
    conn = sqlite3.connect(db_file)
    conn.execute("UPDATE investigations SET data_json = ? WHERE id = 'u_0'", (json.dumps(payload),))
    conn.commit()
    conn.close()
    s2 = compact_artifacts.compact_database_imagery(str(db_file), str(art_dir), backup=True)
    assert s1["backup_path"] != s2["backup_path"]
    assert os.path.isfile(s1["backup_path"]) and os.path.isfile(s2["backup_path"])


# ---------------------------------------------------------------------------
# Phase C (ADV-F5 Backend Auth Guarantees): No query tokens, expired rejected
# ---------------------------------------------------------------------------
def test_phase_c_backend_auth_header_only_and_expired_token_rejected(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "phase_c_test_secret_at_least_32_bytes_long")
    get_settings.cache_clear()
    pdb.init_db()

    inv = run_investigation(mode="demo", owner="alice")
    alice_tok = create_access_token("alice")["access_token"]
    bob_tok = create_access_token("bob")["access_token"]

    # Forge an expired properly signed token
    expired_ts = int(time.time()) - 120
    expired_payload = f"alice.{expired_ts}"
    expired_sig = _sign(expired_payload, get_settings().auth_secret_key)
    expired_tok = base64.urlsafe_b64encode(f"{expired_payload}.{expired_sig}".encode("utf-8")).decode("ascii")

    client = TestClient(app)
    url = f"/api/spill/{inv.id}/imagery/original"

    # Query-string token MUST NOT authenticate
    assert client.get(url).status_code == 401
    assert client.get(f"{url}?token={alice_tok}").status_code == 401
    assert client.get(url, headers={"Authorization": f"Bearer {expired_tok}"}).status_code == 401
    assert client.get(url, headers={"Authorization": f"Bearer {bob_tok}"}).status_code == 404

    ok = client.get(url, headers={"Authorization": f"Bearer {alice_tok}"})
    assert ok.status_code == 200
    assert ok.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert "private" in ok.headers["cache-control"]
    assert "authorization" in ok.headers.get("vary", "").lower()
