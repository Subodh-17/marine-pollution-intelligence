"""
CP-01.1 regressions: reference-aware artifact retention safety, cross-process
concurrency, non-destructive corrupt/missing detection, safe compaction under
tight caps, remote-DB durability contract, and cache/ETag security headers.

All tests use disposable tmp_path SQLite files and artifact directories.
`backend/data/app.db` is never touched.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import get_settings
from app.investigation.orchestrator import _STORE, run_investigation
from app.main import app
from app.persistence import artifacts, compact_artifacts
from app.persistence import db as pdb
from app.satellite.visualization import render_grayscale

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def _clean():
    _STORE.clear()
    yield
    _STORE.clear()
    get_settings.cache_clear()
    pdb.reset_schema_cache()


def _make_distinct_png_file(path, seed: int, size: tuple[int, int] = (256, 256)) -> None:
    rng = np.random.default_rng(seed)
    arr = rng.integers(90, 180, size=size, dtype=np.uint8)
    arr[40:120, 60:110] = rng.integers(10, 45, size=(80, 50), dtype=np.uint8)
    Image.fromarray(arr, mode="L").save(path)


def _valid_png_bytes(seed: int, size: tuple[int, int] = (64, 64)) -> bytes:
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 255, size=size, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr, mode="L").save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# F-1: Referenced artifacts MUST survive size pruning, age pruning, & re-save
# ---------------------------------------------------------------------------
def test_referenced_artifacts_survive_tight_size_cap_and_report_over_capacity(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()

    inv_ids = []
    for idx in range(4):
        sar_path = tmp_path / f"scene_{idx}.png"
        _make_distinct_png_file(sar_path, seed=100 + idx, size=(384, 384))
        inv = run_investigation(mode="real_satellite", image_path=str(sar_path), detector="classical")
        inv_ids.append(inv.id)

    # Audit retention: total referenced bytes exceed 1 MB cap, yet ZERO referenced blobs were evicted
    audit = artifacts.audit_artifacts()
    assert audit["total_bytes"] > 1024 * 1024
    assert audit["status"] == "OVER_CAPACITY_REFERENCED"
    assert audit["missing_referenced_count"] == 0

    _STORE.clear()
    client = TestClient(app)
    for iid in inv_ids:
        assert client.get(f"/api/spill/{iid}").status_code == 200
        for kind in ("original", "processed", "overlay"):
            assert client.get(f"/api/spill/{iid}/imagery/{kind}").status_code == 200

    # Command center and /ready expose the over-capacity observability status cleanly
    cc = client.get("/api/command-center").json()
    assert cc["data_sources"]["artifacts"]["status"] == "OVER_CAPACITY_REFERENCED"
    assert cc["data_sources"]["artifacts"]["over_capacity"] is True
    assert client.get("/ready").json()["checks"]["artifacts"]["status"] == "OVER_CAPACITY_REFERENCED"


def test_referenced_artifacts_survive_age_expiry_while_orphans_pruned(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_AGE_DAYS", "30")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()

    inv = run_investigation(mode="demo")
    ref_sha = inv.satellite["imagery_artifacts"]["original"]["sha256"]
    ref_path = artifacts._blob_path(ref_sha)

    orphan_meta = artifacts.store_png_bytes(_valid_png_bytes(999))
    orphan_path = artifacts._blob_path(orphan_meta["sha256"])

    stale_ts = time.time() - (45 * 86400)
    os.utime(ref_path, (stale_ts, stale_ts))
    os.utime(orphan_path, (stale_ts, stale_ts))

    res = artifacts.prune_artifacts(grace_seconds=0)
    assert res["removed"] == 1
    assert os.path.isfile(ref_path)
    assert not os.path.isfile(orphan_path)
    assert artifacts.load_png_bytes(ref_sha) is not None


def test_shared_hash_survives_until_last_referencing_investigation_removed(monkeypatch):
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_AGE_DAYS", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()

    inv1 = run_investigation(mode="demo", owner="alice")
    inv2 = run_investigation(mode="demo", owner="bob")
    shared_shas = [v["sha256"] for v in inv1.satellite["imagery_artifacts"].values()]

    # Age shared blobs beyond max_age_days and delete ONLY inv2
    stale_ts = time.time() - (5 * 86400)
    with pdb._connect() as conn:
        conn.execute("DELETE FROM investigations WHERE id = ?", (inv2.id,))
    _STORE.clear()
    for sha in shared_shas:
        os.utime(artifacts._blob_path(sha), (stale_ts, stale_ts))

    res1 = artifacts.prune_artifacts(grace_seconds=0)
    assert res1["removed"] == 0
    for sha in shared_shas:
        assert os.path.isfile(artifacts._blob_path(sha))

    # Now delete the last referencing investigation (inv1) -> shared blobs become orphans & prune cleanly
    with pdb._connect() as conn:
        conn.execute("DELETE FROM investigations WHERE id = ?", (inv1.id,))
    _STORE.clear()
    res2 = artifacts.prune_artifacts(grace_seconds=0)
    assert res2["removed"] == len(shared_shas)
    for sha in shared_shas:
        assert artifacts.load_png_bytes(sha) is None


def test_reanalysis_and_resave_of_legacy_inline_row_preserves_all_imagery(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()

    # Create 3 decoupled investigations (> 1 MB total)
    existing_ids = []
    for idx in range(3):
        sar_path = tmp_path / f"existing_{idx}.png"
        _make_distinct_png_file(sar_path, seed=200 + idx, size=(384, 384))
        existing_ids.append(run_investigation(mode="real_satellite", image_path=str(sar_path)).id)

    # Seed a legacy inline row and trigger re-analysis (save_investigation decoupling path C2)
    base_inline_png = render_grayscale(
        np.random.default_rng(77).uniform(0, 1, size=(256, 256)).astype(np.float32)
    )
    legacy_payload = {
        "id": "legacy_c2_reanalyze",
        "created_at": "2026-01-01T00:00:00",
        "mode": "demo",
        "data_sources": {},
        "satellite": {
            "detector_provenance": "CLASSICAL_DARK_SPOT",
            "geometry": {"centroid_lat": 19.05, "centroid_lon": 71.20, "area_km2": 2.0, "area_px": 500},
            "attribution_gating": {"status": "ATTRIBUTION_PERMITTED", "gated": False},
            "original_image": base_inline_png,
            "processed_image": base_inline_png,
            "detection_overlay": base_inline_png,
        },
        "environment": None,
        "drift": {"probable_origin": {"lat": 19.04, "lon": 71.19, "timestamp": "2026-08-28T00:00:00"}},
        "ais_summary": {"window_start": "2026-08-27T12:00:00", "window_end": "2026-08-28T06:00:00"},
        "candidates": [],
        "progress_log": [],
        "config_used": {},
        "processing_time_ms": 5.0,
    }
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES (?, '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 5.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            ("legacy_c2_reanalyze", json.dumps(legacy_payload)),
        )

    _STORE.clear()
    client = TestClient(app)
    r_re = client.post("/api/ais/analyze", params={"investigation_id": "legacy_c2_reanalyze", "search_radius_km": 60, "time_window_hours": 12})
    assert r_re.status_code == 200

    # Both the converted legacy row AND all prior existing rows remain resolvable!
    assert client.get("/api/spill/legacy_c2_reanalyze/imagery/original").status_code == 200
    for iid in existing_ids:
        assert client.get(f"/api/spill/{iid}/imagery/original").status_code == 200


# ---------------------------------------------------------------------------
# Concurrency, grace window & fail-closed DB reference lookup
# ---------------------------------------------------------------------------
def test_grace_window_protects_fresh_uncommitted_orphan_and_lru_evicts_old_orphan(monkeypatch):
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "60")
    get_settings.cache_clear()

    # Store 3 distinct ~465 KB valid noisy PNGs (~1.39 MB > 1 MB cap; evicting 1 leaves ~930 KB <= 1 MB)
    metas = [artifacts.store_png_bytes(_valid_png_bytes(50 + i, size=(680, 680))) for i in range(3)]
    assert sum(m["bytes"] for m in metas) > 1024 * 1024

    # Immediately pruning with default 60s grace protects all 3 uncommitted fresh orphans
    res_fresh = artifacts.prune_artifacts()
    assert res_fresh["removed"] == 0
    assert res_fresh["skipped_grace_period"] == 3

    # Verify load_png_bytes refreshes mtime (LRU touch)
    past = time.time() - 3600
    os.utime(artifacts._blob_path(metas[0]["sha256"]), (past, past))
    assert artifacts.load_png_bytes(metas[0]["sha256"]) is not None
    assert os.path.getmtime(artifacts._blob_path(metas[0]["sha256"])) > time.time() - 10

    # Backdate BOTH #0 (-3600s) and #1 (-7200s) past the 60s grace window; #2 stays fresh.
    # LRU eviction must remove #1 first to fall under 1 MB, keeping #0 and #2 intact.
    older_past = time.time() - 7200
    os.utime(artifacts._blob_path(metas[0]["sha256"]), (past, past))
    os.utime(artifacts._blob_path(metas[1]["sha256"]), (older_past, older_past))

    res_evict = artifacts.prune_artifacts(grace_seconds=60)
    assert res_evict["removed"] == 1
    assert artifacts.load_png_bytes(metas[1]["sha256"]) is None  # oldest-used evicted
    assert artifacts.load_png_bytes(metas[0]["sha256"]) is not None  # newer past-grace kept
    assert artifacts.load_png_bytes(metas[2]["sha256"]) is not None  # still inside grace window


def test_prune_fails_closed_when_database_references_cannot_be_read(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTIFACT_ORPHAN_GRACE_SECONDS", "0")
    get_settings.cache_clear()

    meta = artifacts.store_png_bytes(_valid_png_bytes(11))
    blob = artifacts._blob_path(meta["sha256"])
    stale_ts = time.time() - (60 * 86400)
    os.utime(blob, (stale_ts, stale_ts))

    # Simulate broken DB connection during retention sweep
    monkeypatch.setattr(pdb, "collect_persisted_artifact_refs", lambda: (_ for _ in ()).throw(RuntimeError("DB offline")))
    res = artifacts.prune_artifacts(max_age_days=1, grace_seconds=0)
    assert res["status"] == "ABORTED_REFERENCE_LOOKUP_FAILED"
    assert res["removed"] == 0
    assert os.path.isfile(blob)


def test_multiprocess_concurrent_same_and_distinct_writes_and_pruning_succeed_without_winerror5(tmp_path):
    """Reproduces F-6 cross-process same-hash writes + simultaneous pruning across OS processes."""
    db_path = tmp_path / "mp.db"
    art_dir = tmp_path / "mp_artifacts"
    worker_py = tmp_path / "mp_worker.py"
    worker_py.write_text(
        "\n".join(
            [
                "import io, os, sys",
                f"sys.path.insert(0, {BACKEND_DIR!r})",
                "os.environ.update(",
                f"    DATABASE_PATH={str(db_path)!r},",
                f"    ARTIFACTS_DIR={str(art_dir)!r},",
                "    ENV_PROVIDER='synthetic',",
                "    ARTIFACT_ORPHAN_GRACE_SECONDS='0',",
                ")",
                "import numpy as np",
                "from PIL import Image",
                "from app.persistence import artifacts, db",
                "db.init_db()",
                "wid = int(sys.argv[1])",
                "for k in range(8):",
                "    seed = 1 if k % 2 == 0 else (1000 + wid * 10 + k)",
                "    arr = np.random.default_rng(seed).integers(0, 255, size=(96, 96), dtype=np.uint8)",
                "    buf = io.BytesIO()",
                "    Image.fromarray(arr, mode='L').save(buf, format='PNG')",
                "    meta = artifacts.store_png_bytes(buf.getvalue())",
                "    assert artifacts.load_png_bytes(meta['sha256']) is not None",
                "    if k % 3 == 0:",
                "        artifacts.prune_artifacts()",
                "print('ok')",
            ]
        ),
        encoding="utf-8",
    )

    procs = [
        subprocess.Popen([sys.executable, str(worker_py), str(w)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for w in range(4)
    ]
    outputs = [p.communicate(timeout=120) for p in procs]
    assert all(p.returncode == 0 for p in procs), [o[1].decode(errors="replace")[-400:] for o in outputs]
    # No stray temp files remain
    strays = [f for _, _, fs in os.walk(art_dir) for f in fs if ".tmp-" in f]
    assert strays == []


# ---------------------------------------------------------------------------
# F-5, F-4, F-8: PNG validation, non-destructive corrupt detection, cache headers
# ---------------------------------------------------------------------------
def test_corrupt_and_truncated_blobs_rejected_and_reported_nondestructively(tmp_path):
    # Truncated magic-only PNG rejected on store (A2)
    with pytest.raises(ValueError):
        artifacts.store_png_bytes(b"\x89PNG\r\n\x1a\n" + b"truncated")
    with pytest.raises(ValueError):
        artifacts.store_png_bytes(b"GIF89a...")

    inv = run_investigation(mode="demo")
    sha = inv.satellite["imagery_artifacts"]["overlay"]["sha256"]
    blob_path = artifacts._blob_path(sha)

    # Corrupt stored blob on disk (starts with PNG magic but wrong bytes / hash)
    corrupt_bytes = b"\x89PNG\r\n\x1a\ncorrupt_payload"
    with open(blob_path, "wb") as fh:
        fh.write(corrupt_bytes)

    # Must NEVER serve corrupted payload as 200; must NOT delete or overwrite the corrupt file on audit
    assert artifacts.load_png_bytes(sha) is None
    r = TestClient(app).get(f"/api/spill/{inv.id}/imagery/overlay")
    assert r.status_code == 404

    audit = artifacts.audit_artifacts()
    assert audit["status"] == "DEGRADED_INTEGRITY"
    assert audit["corrupt_count"] >= 1
    assert audit["missing_referenced_count"] >= 1
    assert open(blob_path, "rb").read() == corrupt_bytes

    # store_png_bytes repairs corrupt existing target cleanly when valid bytes for same hash arrive
    valid_bytes = artifacts.resolve_investigation_imagery_bytes(inv, "original")
    orig_sha = inv.satellite["imagery_artifacts"]["original"]["sha256"]
    orig_path = artifacts._blob_path(orig_sha)
    with open(orig_path, "wb") as fh:
        fh.write(b"")  # zero-byte post-crash file (A3)
    artifacts.store_png_bytes(valid_bytes)
    assert artifacts.load_png_bytes(orig_sha) == valid_bytes


def test_imagery_security_headers_and_strict_etag_semantics():
    inv = run_investigation(mode="demo")
    sha = inv.satellite["imagery_artifacts"]["original"]["sha256"]
    client = TestClient(app)

    r1 = client.get(f"/api/spill/{inv.id}/imagery/original")
    assert r1.status_code == 200
    assert r1.headers["etag"] == f'"{sha}"'
    assert "no-cache" in r1.headers["cache-control"]
    assert "private" in r1.headers["cache-control"]
    assert "authorization" in r1.headers.get("vary", "").lower()
    assert r1.headers.get("x-content-type-options") == "nosniff"

    # Mismatched ETag MUST return full 200 (kills E7/E8)
    assert client.get(f"/api/spill/{inv.id}/imagery/original", headers={"If-None-Match": '"wronghash"'}).status_code == 200
    assert client.get(f"/api/spill/{inv.id}/imagery/original", headers={"If-None-Match": f'"{sha}"'}).status_code == 304
    assert client.get(f"/api/spill/{inv.id}/imagery/original", headers={"If-None-Match": f'W/"{sha}"'}).status_code == 304
    assert client.get(f"/api/spill/{inv.id}/imagery/original", headers={"If-None-Match": "*"}).status_code == 304


# ---------------------------------------------------------------------------
# F-2 & Remote DB Durability Contract
# ---------------------------------------------------------------------------
def test_compaction_under_tiny_cap_preserves_all_rows_creates_backup_and_guards_mismatched_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTIFACT_RETENTION_MAX_MB", "1")
    get_settings.cache_clear()

    db_file = tmp_path / "f2_cap.db"
    art_dir = tmp_path / "artifacts"
    conn = sqlite3.connect(db_file)
    conn.executescript(pdb._SCHEMA)
    for idx in range(6):
        arr = np.random.default_rng(300 + idx).uniform(0, 1, size=(256, 256)).astype(np.float32)
        b64_a = render_grayscale(arr)
        b64_b = render_grayscale(1.0 - arr)
        payload = {
            "id": f"cap_{idx}",
            "created_at": "2026-01-01T00:00:00",
            "mode": "demo",
            "data_sources": {},
            "satellite": {
                "detector_provenance": "CLASSICAL_DARK_SPOT",
                "original_image": b64_a,
                "processed_image": b64_b,
                "detection_overlay": b64_a,
            },
            "environment": None,
            "drift": {},
            "ais_summary": {},
            "candidates": [],
            "progress_log": [],
            "config_used": {},
            "processing_time_ms": 1.0,
        }
        conn.execute(
            "INSERT INTO investigations VALUES (?, '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 1.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            (f"cap_{idx}", json.dumps(payload)),
        )
    conn.commit()
    conn.close()

    # Wrong artifacts_dir refused without explicit override
    with pytest.raises(ValueError, match="does not match configured ARTIFACTS_DIR"):
        compact_artifacts.compact_database_imagery(str(db_file), str(tmp_path / "wrong_dir"))

    # Default live app.db path refused without confirm flag
    live_path = os.path.abspath(os.path.join(BACKEND_DIR, "data", "app.db"))
    if os.path.isfile(live_path):
        with pytest.raises(PermissionError, match="Refusing to compact"):
            compact_artifacts.compact_database_imagery(live_path, str(art_dir))

    # Real compaction under 1 MB cap: zero evicted rows, backup created, every blob verified
    summary = compact_artifacts.compact_database_imagery(
        str(db_file), str(art_dir), dry_run=False, vacuum=True, backup=True
    )
    assert summary["rows_compacted"] == 6
    assert summary["blobs_verified"] >= 6
    assert summary["backup_path"] and os.path.isfile(summary["backup_path"])

    monkeypatch.setenv("DATABASE_PATH", str(db_file))
    get_settings.cache_clear()
    client = TestClient(app)
    for idx in range(6):
        assert client.get(f"/api/spill/cap_{idx}/imagery/original").status_code == 200
        assert client.get(f"/api/spill/cap_{idx}/imagery/processed").status_code == 200


def test_remote_database_url_without_explicit_artifacts_dir_stays_inline_safe(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/marine")
    monkeypatch.delenv("ARTIFACTS_DIR", raising=False)
    monkeypatch.delenv("ALLOW_EPHEMERAL_ARTIFACTS_WITH_DATABASE_URL", raising=False)
    get_settings.cache_clear()

    s = get_settings()
    assert s.artifacts_ephemeral_with_remote_db is True
    assert s.should_decouple_artifacts is False

    # Mock DB persistence cleanly so run_investigation proves inline retention in that mode
    monkeypatch.setenv("DATABASE_ENABLED", "false")
    get_settings.cache_clear()
    inv = run_investigation(mode="demo")
    assert inv.satellite["original_image"].startswith("data:image/png;base64,")
    assert "imagery_artifacts" not in inv.satellite

    # Explicitly setting durable ARTIFACTS_DIR enables decoupling with remote DB
    monkeypatch.setenv("ARTIFACTS_DIR", str(tmp_path / "durable_mount"))
    monkeypatch.setenv("DATABASE_ENABLED", "false")
    get_settings.cache_clear()
    assert get_settings().artifacts_ephemeral_with_remote_db is False
    assert get_settings().should_decouple_artifacts is True
