"""
CP-01 regressions: content-addressed SAR imagery artifact decoupling, lazy
serving, ownership fail-closed gating, legacy base64 compatibility, eviction
fallback, retention pruning, concurrency, and offline DB compaction.

All databases and artifact directories live strictly under pytest's tmp_path.
`backend/data/app.db` is never touched.
"""
from __future__ import annotations

import base64
import concurrent.futures
import json
import os
import sqlite3
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import get_settings
from app.investigation.orchestrator import _STORE, get_investigation, run_investigation
from app.main import app
from app.persistence import artifacts, compact_artifacts
from app.persistence import db as pdb
from app.satellite.visualization import render_grayscale


@pytest.fixture(autouse=True)
def _clean():
    _STORE.clear()
    yield
    _STORE.clear()
    get_settings.cache_clear()
    pdb.reset_schema_cache()


def _png_bytes(seed_val: int, size: tuple[int, int] = (64, 64)) -> bytes:
    arr = np.full(size, seed_val, dtype=np.uint8)
    arr[4:16, 4:16] = (seed_val + 80) % 255
    img = Image.fromarray(arr, mode="L")
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_new_demo_investigation_persists_compact_data_json_and_serves_pngs():
    inv = run_investigation(mode="demo")
    inv_id = inv.id

    # Verify DB row data_json is compact (< 100 KB) and contains zero inline base64 PNG strings
    with pdb._connect() as conn:
        row = conn.execute(
            "SELECT data_json, LENGTH(data_json) AS sz FROM investigations WHERE id = ?",
            (inv_id,),
        ).fetchone()
    assert row is not None
    assert row["sz"] < 100 * 1024, f"expected < 100KB data_json, got {row['sz']} bytes"
    assert "data:image/png;base64," not in row["data_json"]

    # Simulate restart and verify /api/spill/{id} + lazy imagery endpoints serve identical PNGs
    _STORE.clear()
    client = TestClient(app)
    r_inv = client.get(f"/api/spill/{inv_id}")
    assert r_inv.status_code == 200
    sat = r_inv.json()["satellite"]
    assert sat["original_image"] == f"/api/spill/{inv_id}/imagery/original"
    assert sat["processed_image"] == f"/api/spill/{inv_id}/imagery/processed"
    assert sat["detection_overlay"] == f"/api/spill/{inv_id}/imagery/overlay"

    for kind in ("original", "processed", "overlay"):
        r_img = client.get(f"/api/spill/{inv_id}/imagery/{kind}")
        assert r_img.status_code == 200
        assert r_img.headers["content-type"] == "image/png"
        assert "private" in r_img.headers.get("cache-control", "")
        assert r_img.content.startswith(b"\x89PNG\r\n\x1a\n")
        etag = r_img.headers["etag"]

        r_304 = client.get(f"/api/spill/{inv_id}/imagery/{kind}", headers={"If-None-Match": etag})
        assert r_304.status_code == 304


def test_real_satellite_upload_persists_compact_data_json(tmp_path):
    # Create synthetic grayscale GeoTIFF/PNG upload
    sar_path = tmp_path / "synthetic_sar.png"
    sar_arr = np.random.default_rng(7).integers(80, 160, size=(128, 128), dtype=np.uint8)
    sar_arr[30:90, 40:60] = 20
    Image.fromarray(sar_arr, mode="L").save(sar_path)

    inv = run_investigation(mode="real_satellite", image_path=str(sar_path), detector="classical")
    with pdb._connect() as conn:
        row = conn.execute("SELECT data_json FROM investigations WHERE id = ?", (inv.id,)).fetchone()
    assert len(row["data_json"].encode("utf-8")) < 100 * 1024
    assert "data:image/png;base64," not in row["data_json"]
    assert TestClient(app).get(f"/api/spill/{inv.id}/imagery/overlay").content.startswith(b"\x89PNG\r\n\x1a\n")


def test_imagery_endpoint_enforces_ownership_and_kind_validation(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "cp01-test-secret")
    monkeypatch.setenv("AUTH_ALLOW_REGISTRATION", "true")
    get_settings.cache_clear()
    pdb.init_db()

    client = TestClient(app)
    r_a = client.post("/api/auth/register", json={"username": "alice", "password": "pw_alice_123"})
    r_b = client.post("/api/auth/register", json={"username": "bob", "password": "pw_bob_123"})
    tok_a = {"Authorization": f"Bearer {r_a.json()['access_token']}"}
    tok_b = {"Authorization": f"Bearer {r_b.json()['access_token']}"}

    # Alice runs an investigation; Bob creates an identical demo (same SHA-256 blobs!)
    r_create = client.post("/api/spill/detect", params={"mode": "demo"}, headers=tok_a)
    assert r_create.status_code == 200
    alice_id = r_create.json()["id"]

    # Owner succeeds; unauthenticated -> 401; non-owner -> 404; invalid kind -> 400
    assert client.get(f"/api/spill/{alice_id}/imagery/original", headers=tok_a).status_code == 200
    assert client.get(f"/api/spill/{alice_id}/imagery/original").status_code == 401
    assert client.get(f"/api/spill/{alice_id}/imagery/original", headers=tok_b).status_code == 404
    assert client.get(f"/api/spill/{alice_id}/imagery/..%2Fsecrets", headers=tok_a).status_code in (400, 404)
    assert client.get(f"/api/spill/{alice_id}/imagery/badkind", headers=tok_a).status_code == 400

    # Path traversal guards inside artifacts module directly
    with pytest.raises(ValueError):
        artifacts._blob_path("../etc/passwd")
    with pytest.raises(ValueError):
        artifacts._blob_path("not-hex")


def test_legacy_inline_base64_row_loads_and_serves_seamlessly():
    legacy_b64_orig = render_grayscale(np.linspace(0.0, 1.0, 64 * 64, dtype=np.float32).reshape(64, 64))
    legacy_b64_proc = render_grayscale(np.full((64, 64), 0.4, dtype=np.float32))
    legacy_payload = {
        "id": "legacy_inline_1",
        "created_at": "2026-01-01T00:00:00",
        "mode": "demo",
        "data_sources": {},
        "satellite": {
            "detector_provenance": "CLASSICAL_DARK_SPOT",
            "original_image": legacy_b64_orig,
            "processed_image": legacy_b64_proc,
            "detection_overlay": legacy_b64_orig,
            "attribution_status": "ATTRIBUTION_PERMITTED",
        },
        "environment": None,
        "drift": {},
        "ais_summary": {},
        "candidates": [],
        "progress_log": [],
        "config_used": {},
        "processing_time_ms": 5.0,
    }
    pdb.init_db()
    with pdb._connect() as conn:
        conn.execute(
            "INSERT INTO investigations VALUES (?, ?, 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 5.0, 0, ?, 'ATTRIBUTION_PERMITTED')",
            ("legacy_inline_1", "2026-01-01T00:00:00", json.dumps(legacy_payload)),
        )

    client = TestClient(app)
    r_inv = client.get("/api/spill/legacy_inline_1")
    assert r_inv.status_code == 200
    assert r_inv.json()["satellite"]["original_image"].startswith("data:image/png;base64,")

    # Even lazy imagery endpoint can decode and serve legacy inline rows!
    r_img = client.get("/api/spill/legacy_inline_1/imagery/original")
    assert r_img.status_code == 200
    assert r_img.content.startswith(b"\x89PNG\r\n\x1a\n")


def test_evicted_artifact_returns_clean_404_not_500():
    inv = run_investigation(mode="demo")
    sha = inv.satellite["imagery_artifacts"]["overlay"]["sha256"]
    blob_path = artifacts._blob_path(sha)
    assert os.path.isfile(blob_path)
    os.remove(blob_path)

    client = TestClient(app)
    assert client.get(f"/api/spill/{inv.id}").status_code == 200
    r_missing = client.get(f"/api/spill/{inv.id}/imagery/overlay")
    assert r_missing.status_code == 404
    assert "not found" in r_missing.json()["detail"].lower()


def test_unwritable_artifacts_dir_falls_back_gracefully_to_inline(monkeypatch, tmp_path):
    blocker = tmp_path / "artifacts_is_a_file"
    blocker.write_text("cannot mkdir here")
    monkeypatch.setenv("ARTIFACTS_DIR", str(blocker))
    get_settings.cache_clear()

    inv = run_investigation(mode="demo")
    assert inv.satellite["original_image"].startswith("data:image/png;base64,")
    assert TestClient(app).get(f"/api/spill/{inv.id}/imagery/original").status_code == 200


def test_deduplication_retention_pruning_and_concurrent_stores(tmp_path):
    art_dir = str(tmp_path / "concurrent_artifacts")
    # Concurrent identical/distinct writes must never fail or corrupt PNGs
    blobs = [_png_bytes(i * 17) for i in range(6)] * 2

    def _write(raw):
        return artifacts.store_png_bytes(raw, artifacts_dir=art_dir)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        metas = list(ex.map(_write, blobs))

    unique_shas = {m["sha256"] for m in metas}
    assert len(unique_shas) == 6
    for sha in unique_shas:
        loaded = artifacts.load_png_bytes(sha, artifacts_dir=art_dir)
        assert loaded is not None and loaded.startswith(b"\x89PNG\r\n\x1a\n")

    # Age an older blob and verify LRU retention keeps pinned newest blobs while pruning old ones
    sorted_shas = [m["sha256"] for m in metas[:6]]
    old_path = artifacts._blob_path(sorted_shas[0], art_dir)
    stale_ts = time.time() - (40 * 86400)
    os.utime(old_path, (stale_ts, stale_ts))

    res = artifacts.prune_artifacts(art_dir, max_mb=0, max_age_days=30, pinned_sha256s={sorted_shas[-1]})
    assert res["removed"] >= 1
    assert artifacts.load_png_bytes(sorted_shas[0], art_dir) is None
    assert artifacts.load_png_bytes(sorted_shas[-1], art_dir) is not None


def test_offline_compaction_cli_migrates_legacy_rows_idempotently(tmp_path):
    db_file = tmp_path / "legacy_compaction.db"
    art_dir = tmp_path / "artifacts"

    conn = sqlite3.connect(db_file)
    conn.executescript(pdb._SCHEMA)
    # Build genuinely large (>100 KB JSON) legacy rows with inline PNGs
    img_arr = np.random.default_rng(42).uniform(0, 1, size=(256, 256)).astype(np.float32)
    b64_1 = render_grayscale(img_arr)
    b64_2 = render_grayscale(1.0 - img_arr)
    for idx in range(3):
        payload = {
            "id": f"leg_{idx}",
            "created_at": "2026-01-01T00:00:00",
            "mode": "demo",
            "data_sources": {"satellite": "Sentinel-1"},
            "satellite": {
                "detector_provenance": "CLASSICAL_DARK_SPOT",
                "original_image": b64_1,
                "processed_image": b64_2,
                "detection_overlay": b64_1,
                "custom_telemetry": {"keep_me": idx},
            },
            "environment": None,
            "drift": {"probable_origin": {"lat": 19.0, "lon": 71.0}},
            "ais_summary": {},
            "candidates": [{"mmsi": "123456789"}],
            "progress_log": [],
            "config_used": {},
            "processing_time_ms": 10.0,
        }
        conn.execute(
            "INSERT INTO investigations VALUES (?, '2026-01-01', 'demo', 'anonymous', 'CLASSICAL_DARK_SPOT', 10.0, 1, ?, 'ATTRIBUTION_PERMITTED')",
            (f"leg_{idx}", json.dumps(payload)),
        )
    conn.commit()
    conn.close()

    # Dry-run must leave DB & artifacts untouched
    dry = compact_artifacts.compact_database_imagery(str(db_file), str(art_dir), dry_run=True)
    assert dry["rows_scanned"] == 3
    assert dry["rows_compacted"] == 3
    assert not (art_dir / "blobs").exists()

    # Real compaction with VACUUM
    summary = compact_artifacts.compact_database_imagery(str(db_file), str(art_dir), dry_run=False, vacuum=True)
    assert summary["rows_compacted"] == 3
    assert summary["json_bytes_after"] < summary["json_bytes_before"] * 0.25

    # Verify non-image metadata intact & PNG blobs valid
    conn2 = sqlite3.connect(db_file)
    for idx in range(3):
        raw_j = conn2.execute("SELECT data_json FROM investigations WHERE id = ?", (f"leg_{idx}",)).fetchone()[0]
        assert len(raw_j) < 100 * 1024
        doc = json.loads(raw_j)
        assert doc["satellite"]["custom_telemetry"] == {"keep_me": idx}
        assert doc["candidates"] == [{"mmsi": "123456789"}]
        assert doc["satellite"]["original_image"] == f"/api/spill/leg_{idx}/imagery/original"
        sha = doc["satellite"]["imagery_artifacts"]["original"]["sha256"]
        assert artifacts.load_png_bytes(sha, str(art_dir)) == artifacts.decode_png_data_uri(b64_1)
    conn2.close()

    # Idempotent re-run compacts 0 additional rows
    second = compact_artifacts.compact_database_imagery(str(db_file), str(art_dir))
    assert second["rows_compacted"] == 0
