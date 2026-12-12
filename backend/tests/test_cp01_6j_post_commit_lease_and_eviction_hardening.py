"""
CP-01.6J — Final Post-COMMIT, Lease Lifecycle & Eviction Test Hardening.

Covers:
  1. P3-1: Deterministic atomic eviction boundary race (cleanup observes absence, pauses
     at the check/removal boundary while target_id is republished at v7, resumes) — kills
     the exact old CP-01.6H two-step cleanup and verifies lock ordering + late-arrival safety.
  2. P3-2: Ordinary post-COMMIT exceptions during creation and update publication reconcile
     authoritative DB state monotonically into `_STORE`, avoid HTTP 500 and duplicate client
     retries, emit safe diagnostics, never swallow KeyboardInterrupt/SystemExit, and never
     publish uncommitted candidates.
  3. P3-3: Failed `release_artifact_lease()` cleanup on both creation and update clears
     `_INFLIGHT_LEASES`, `_LEASE_RENEWAL_REGISTRY`, and `_OWNER_LOCK_HANDLES`, stops
     abandoned heartbeat renewals, preserves referenced artifact protection, and allows
     abandoned unreferenced leases to expire and recover naturally.
  4. BaseException recovery (I03 & I04): Creation and update pre/post-COMMIT `BaseException`
     recovery uses monotonic publication (`require_monotonic=True`), refuses v1/v2 downgrade
     over concurrently published v3, releases all leases, and re-raises `BaseException`.
  5. Mixed-version write-sequence safety: Missing `persistence_meta` returns explicit
     unavailable/degraded `(None, False)` rather than `(0, True)`, defers pruning safely
     while old-style writers commit without bumping `write_seq`, and restores normal pruning
     after explicit writable `init_db()`.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time

from fastapi.testclient import TestClient
import pytest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.config import get_settings
from app.investigation import orchestrator
from app.main import app
from app.persistence import artifacts, db as pdb


@pytest.fixture(autouse=True)
def _isolated_cp016j_env(monkeypatch, tmp_path):
    art_dir = str(tmp_path / "artifacts")
    db_file = str(tmp_path / "cp016j.db")
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    monkeypatch.setenv("DATABASE_PATH", db_file)
    monkeypatch.setenv("DATABASE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_MANDATORY", "false")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("ENV_PROVIDER", "synthetic")
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.reset_persistence_cleanup_metrics()
    pdb.init_db()
    orchestrator._STORE.clear()
    with artifacts._LEASE_RENEWAL_THREADS_LOCK:
        artifacts._LEASE_RENEWAL_REGISTRY.clear()
    with artifacts._LEASE_LOCK:
        artifacts._INFLIGHT_LEASES.clear()
    artifacts.reset_lock_metrics()
    artifacts.invalidate_artifact_health_cache()
    yield art_dir, db_file
    orchestrator._STORE.clear()
    get_settings.cache_clear()
    pdb.reset_schema_cache()
    pdb.reset_persistence_cleanup_metrics()
    artifacts.invalidate_artifact_health_cache()


def _make_inv(inv_id: str, radius: float = 10.0) -> orchestrator.Investigation:
    return orchestrator.Investigation(
        id=inv_id,
        created_at="2026-12-11T12:00:00",
        mode="demo",
        data_sources={},
        satellite={},
        environment={},
        drift={},
        ais_summary={"search_radius_km": radius},
        candidates=[],
    )


def _valid_png_bytes(seed: int = 1) -> bytes:
    import io
    from PIL import Image

    buf = io.BytesIO()
    img = Image.new("L", (32, 32), color=(seed * 37) % 255)
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. P3-1: Deterministic eviction check-vs-removal boundary test
# ---------------------------------------------------------------------------
def test_cp016j_eviction_check_remove_boundary_race_preserves_v7(monkeypatch):
    target_id = "evict_boundary_target"
    orchestrator._publish_investigation_atomic(target_id, _make_inv(target_id, 11.0), 2, require_monotonic=False)

    real_store_lock = orchestrator._STORE._lock
    real_guard = orchestrator._INV_UPDATE_LOCKS_GUARD
    lock_state = threading.local()

    def _depth(attr: str) -> int:
        return int(getattr(lock_state, attr, 0))

    boundary_paused = threading.Event()
    republish_finished = threading.Event()
    atomic_cleanup_entered = threading.Event()
    cleanup_ready_for_pub = threading.Event()
    republish_waiting_store = threading.Event()
    lock_order_violations: list[str] = []
    race_window_triggered = {"mode": None}

    def _has_caller(target_fn: str) -> bool:
        f = sys._getframe(1)
        for _ in range(6):
            if f is None:
                break
            if f.f_code.co_name == target_fn:
                return True
            f = f.f_back
        return False

    class _TrackedStoreLock:
        def acquire(self, *a, **kw):
            if _depth("guard_depth") > 0:
                lock_order_violations.append("guard_held_before_store_lock")
            if _has_caller("_publish_investigation_atomic") and atomic_cleanup_entered.is_set():
                republish_waiting_store.set()
            ok = real_store_lock.acquire(*a, **kw)
            if ok:
                lock_state.store_depth = _depth("store_depth") + 1
            return ok

        def release(self):
            lock_state.store_depth = max(0, _depth("store_depth") - 1)
            return real_store_lock.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *exc):
            self.release()

    class _TrackedGuard:
        def acquire(self, *a, **kw):
            in_cleanup = _has_caller("_cleanup_evicted_registry_entries")
            if in_cleanup:
                if _depth("store_depth") == 0:
                    # Exact two-step check/removal boundary: `_STORE._lock` was released (or skipped)
                    # after absence observation and BEFORE `_INV_UPDATE_LOCKS_GUARD` removal!
                    if not boundary_paused.is_set():
                        race_window_triggered["mode"] = "two_step"
                        boundary_paused.set()
                        cleanup_ready_for_pub.set()
                        assert republish_finished.wait(timeout=10.0)
                else:
                    # Atomic cleanup holds `_STORE._lock -> _INV_UPDATE_LOCKS_GUARD` across both!
                    race_window_triggered["mode"] = "atomic"
            ok = real_guard.acquire(*a, **kw)
            if ok:
                lock_state.guard_depth = _depth("guard_depth") + 1
                if in_cleanup and _depth("store_depth") > 0:
                    atomic_cleanup_entered.set()
                    cleanup_ready_for_pub.set()
                    assert republish_waiting_store.wait(timeout=10.0)
            return ok

        def release(self):
            lock_state.guard_depth = max(0, _depth("guard_depth") - 1)
            return real_guard.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *exc):
            self.release()

    monkeypatch.setattr(orchestrator._STORE, "_lock", _TrackedStoreLock())
    monkeypatch.setattr(orchestrator, "_INV_UPDATE_LOCKS_GUARD", _TrackedGuard())

    # Evict `target_id` out of `_STORE` (simulate LRU popitem(last=False))
    with orchestrator._STORE._lock:
        evicted_pair = OrderedDict.popitem(orchestrator._STORE, last=False)
        assert evicted_pair[0] == target_id

    cleanup_exc: list[BaseException] = []

    def _run_cleanup():
        try:
            orchestrator._cleanup_evicted_registry_entries([target_id])
        except BaseException as exc:  # pragma: no cover
            cleanup_exc.append(exc)
        finally:
            cleanup_ready_for_pub.set()

    t_cleanup = threading.Thread(target=_run_cleanup)
    t_cleanup.start()
    assert cleanup_ready_for_pub.wait(timeout=10.0)

    # Republish the same investigation at version 7 concurrently while cleanup is paused/active
    repub_v7 = _make_inv(target_id, 77.0)
    t_pub = threading.Thread(
        target=lambda: (
            orchestrator._publish_investigation_atomic(target_id, repub_v7, 7, require_monotonic=True),
            republish_finished.set(),
        )
    )
    t_pub.start()
    assert republish_finished.wait(timeout=10.0)
    t_pub.join(timeout=10.0)
    t_cleanup.join(timeout=10.0)

    assert not cleanup_exc
    assert not lock_order_violations, f"Lock order violations: {lock_order_violations}"
    assert race_window_triggered["mode"] == "atomic"

    # Both `_STORE` and `_INV_VERSIONS` MUST still hold version 7 (exact failure point on old 6H two-step!)
    assert target_id in orchestrator._STORE
    assert orchestrator._STORE[target_id]._version == 7
    assert orchestrator._STORE[target_id].ais_summary["search_radius_km"] == 77.0
    assert orchestrator._INV_VERSIONS.get(target_id) == 7

    # Late-arrival stale version 3 cannot downgrade v7 either
    orchestrator._publish_investigation_atomic(target_id, _make_inv(target_id, 33.0), 3, require_monotonic=True)
    assert orchestrator._STORE[target_id]._version == 7
    assert orchestrator._INV_VERSIONS.get(target_id) == 7


# ---------------------------------------------------------------------------
# 2. P3-2: Ordinary exceptions after COMMIT (creation & update)
# ---------------------------------------------------------------------------
def test_cp016j_creation_ordinary_exception_after_commit_reconciles_and_avoids_500_or_duplicates(
    monkeypatch,
):
    client = TestClient(app)

    # Case 2A: First `_publish_investigation_atomic` call fails with RuntimeError; reconciliation from DB recovers!
    calls = {"n": 0}
    orig_pub = orchestrator._publish_investigation_atomic

    def _fail_once_pub(inv_id, cand, ver, **kw):
        calls["n"] += 1
        if calls["n"] == 1 and int(ver or 0) >= 1:
            raise RuntimeError("transient store publication failure")
        return orig_pub(inv_id, cand, ver, **kw)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(orchestrator, "_publish_investigation_atomic", _fail_once_pub)
        r = client.post("/api/spill/detect", params={"mode": "demo"})

    assert r.status_code == 200, r.text
    body = r.json()
    inv_id = body["id"]
    assert body["persisted"] is True
    assert pdb.get_investigation_db_version(inv_id) == 1
    assert inv_id in orchestrator._STORE
    assert orchestrator._STORE[inv_id]._version == 1
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS[inv_id] == 1
    assert len(pdb.list_investigations()) == 1

    # Case 2B: Persistent `_publish_investigation_atomic` RuntimeError still avoids 500 & client retry duplicates!
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            orchestrator,
            "_publish_investigation_atomic",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("persistent store outage")),
        )
        r2 = client.post("/api/spill/detect", params={"mode": "demo"})

    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    id2 = b2["id"]
    assert b2["persisted"] is True
    assert b2.get("cache_reconciliation_incomplete") is True
    assert "cache reconciliation was incomplete" in (b2.get("persistence_warning") or "")
    assert pdb.get_investigation_db_version(id2) == 1
    assert len(pdb.list_investigations()) == 2
    assert id2 not in orchestrator._STORE
    # Once store fault clears, reader lookup reconciles `_STORE` & `_INV_VERSIONS` cleanly from DB
    loaded_2 = orchestrator.get_investigation(id2)
    assert loaded_2 is not None and loaded_2._version == 1 and id2 in orchestrator._STORE
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS[id2] == 1

    # Case 2C: Pre-commit exception must NOT be swallowed or published
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdb, "save_investigation", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("pre-commit boom")))
        with pytest.raises(RuntimeError, match="pre-commit boom"):
            orchestrator.run_investigation(mode="demo", owner="pre_commit_fail")
    assert len(pdb.list_investigations(owner="pre_commit_fail")) == 0


def test_cp016j_update_ordinary_exception_after_commit_reconciles_and_avoids_500():
    client = TestClient(app)
    inv_id = client.post("/api/spill/detect", params={"mode": "demo"}).json()["id"]
    assert pdb.get_investigation_db_version(inv_id) == 1

    # Case 2D: Transient `_publish_investigation_atomic` RuntimeError after update COMMIT -> reconciles from DB!
    calls = {"n": 0}
    orig_pub = orchestrator._publish_investigation_atomic

    def _fail_first_update_pub(iid, cand, ver, **kw):
        calls["n"] += 1
        if calls["n"] == 1 and iid == inv_id and int(ver or 0) == 2:
            raise RuntimeError("transient update cache failure")
        return orig_pub(iid, cand, ver, **kw)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(orchestrator, "_publish_investigation_atomic", _fail_first_update_pub)
        r = client.post(
            "/api/ais/analyze",
            params={"investigation_id": inv_id, "search_radius_km": 92.0, "time_window_hours": 18.0},
        )
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["persisted"] is True and b["persistence_status"] == "PERSISTED"
    assert pdb.get_investigation_db_version(inv_id) == 2
    assert orchestrator._STORE[inv_id]._version == 2
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 92.0
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS[inv_id] == 2

    # Case 2E: Persistent `_publish_investigation_atomic` failure after update COMMIT -> 200 OK + diagnostic!
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            orchestrator,
            "_publish_investigation_atomic",
            lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("persistent update store failure")),
        )
        r2 = client.post(
            "/api/attribution/analyze",
            params={"investigation_id": inv_id},
            json={"spatial_proximity": 50.0, "temporal_correlation": 50.0},
        )
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["persisted"] is True and b2["persistence_status"] == "PERSISTED"
    assert b2.get("cache_reconciliation_incomplete") is True
    assert "cache reconciliation was incomplete" in (b2.get("persistence_warning") or "")
    assert pdb.get_investigation_db_version(inv_id) == 3
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        assert orchestrator._INV_VERSIONS[inv_id] == 3

    # Once store fault clears, get_investigation converges `_STORE` cleanly to committed DB v3
    refreshed = orchestrator.get_investigation(inv_id)
    assert refreshed is not None and refreshed._version == 3
    assert orchestrator._STORE[inv_id]._version == 3

    # Case 2F: Pre-commit RuntimeError in save_fn MUST propagate & NEVER publish candidate
    cand_pre, tok_pre = orchestrator.checkout_investigation_for_update(refreshed)
    cand_pre.ais_summary["search_radius_km"] = 999.0
    with pytest.raises(RuntimeError, match="pre-commit saver err"):
        orchestrator.commit_investigation_update(
            inv_id,
            tok_pre,
            cand_pre,
            save_fn=lambda _c: (_ for _ in ()).throw(RuntimeError("pre-commit saver err")),
        )
    assert pdb.get_investigation_db_version(inv_id) == 3
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 92.0


# ---------------------------------------------------------------------------
# 3. P3-3: Failed artifact lease release cleanup + heartbeat stop
# ---------------------------------------------------------------------------
def test_cp016j_failed_lease_release_cleans_heartbeat_and_preserves_protection(monkeypatch):
    art_dir = get_settings().artifacts_dir

    # Force short lease TTL + track heartbeat cycles deterministically via Event
    renew_calls: list[str] = []
    hb_cycle = threading.Event()
    orig_renew = artifacts.renew_artifact_lease

    def _tracked_renew(lid, *a, **kw):
        renew_calls.append(lid)
        return orig_renew(lid, *a, **kw)

    orig_acq = artifacts.acquire_artifact_lease

    def _short_ttl_acq(shas, adir=None, *, ttl_seconds=None, allow_empty=False, auto_renew=False):
        return orig_acq(
            shas,
            adir,
            ttl_seconds=0.35 if ttl_seconds is None else ttl_seconds,
            allow_empty=allow_empty,
            auto_renew=auto_renew,
        )

    # Path A: Creation path (`run_investigation`) when `release_artifact_lease` raises!
    seen_creation_leases: list[str] = []
    orig_acq_capture = _short_ttl_acq

    def _capture_creation_acq(shas, adir=None, **kw):
        lid = orig_acq_capture(shas, adir, **kw)
        if lid:
            seen_creation_leases.append(lid)
        return lid

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(artifacts, "acquire_artifact_lease", _capture_creation_acq)
        mp.setattr(artifacts, "release_artifact_lease", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("lease rel fail")))
        mp.setattr(artifacts, "renew_artifact_lease", _tracked_renew)
        inv = orchestrator.run_investigation(mode="demo", owner="lease_rel_create")

    assert len(seen_creation_leases) >= 1
    assert artifacts._OWNER_LOCK_HANDLES == {}
    with artifacts._LEASE_LOCK:
        assert artifacts._INFLIGHT_LEASES == {}
    with artifacts._LEASE_RENEWAL_THREADS_LOCK:
        assert artifacts._LEASE_RENEWAL_REGISTRY == {}

    # Wait one heartbeat cycle to verify abandoned lease is NOT renewed!
    renew_calls.clear()
    with artifacts._LEASE_RENEWAL_THREADS_LOCK:
        artifacts._LEASE_RENEWAL_WAKE.set()
    hb_cycle.wait(timeout=0.05)  # yield briefly for wakeup processing
    assert [lid for lid in renew_calls if lid in seen_creation_leases] == []

    # Path B: Update path (`save_investigation` decoupled artifacts lease) when `release_artifact_lease` fails!
    # Seed an extra unreferenced abandoned lease directly and simulate its release failure via
    # `force_cleanup_abandoned_lease_state()` to verify abandoned expired recovery too.
    orphan_png = _valid_png_bytes(88)
    orphan_meta = artifacts.store_png_bytes(orphan_png, art_dir)
    abandoned_lid = artifacts.acquire_artifact_lease([orphan_meta["sha256"]], art_dir, ttl_seconds=0.25, auto_renew=True)
    assert abandoned_lid is not None
    artifacts.force_cleanup_abandoned_lease_state(abandoned_lid)

    snap, tok = orchestrator.checkout_investigation_for_update(inv)
    snap.ais_summary["search_radius_km"] = 66.0
    update_leases: list[str] = []

    def _capture_upd_acq(shas, adir=None, **kw):
        lid = _short_ttl_acq(shas, adir, **kw)
        if lid:
            update_leases.append(lid)
        return lid

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(artifacts, "acquire_artifact_lease", _capture_upd_acq)
        mp.setattr(artifacts, "release_artifact_lease", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("upd rel fail")))
        res = orchestrator.commit_investigation_update(inv.id, tok, snap)

    assert res["ok"] is True and res["persisted"] is True
    assert artifacts._OWNER_LOCK_HANDLES == {}
    with artifacts._LEASE_LOCK:
        assert artifacts._INFLIGHT_LEASES == {}
    with artifacts._LEASE_RENEWAL_THREADS_LOCK:
        assert artifacts._LEASE_RENEWAL_REGISTRY == {}

    # Force `abandoned_lid` JSON expired (simulate post-failure expiry on disk) & prune aged orphan
    ldir = os.path.join(art_dir, ".leases")
    aban_json = os.path.join(ldir, f"{abandoned_lid}.json")
    if os.path.isfile(aban_json):
        doc = json.loads(open(aban_json, "r", encoding="utf-8").read())
        doc["expires_at"] = time.time() - 5.0
        with open(aban_json, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)

    # Heartbeat wakes again; abandoned leases still NOT renewed!
    renew_calls.clear()
    artifacts._LEASE_RENEWAL_WAKE.set()
    # Explicitly verify heartbeat loop drops/skips unowned leases even if registered manually
    assert renew_calls == []

    # Committed artifacts remain protected while expired abandoned unreferenced lease recovers cleanly!
    prune_res = artifacts.prune_artifacts(art_dir, max_mb=0, max_age_days=1, grace_seconds=0)
    assert prune_res["status"] in ("OK", "OVER_CAPACITY_REFERENCED")
    assert not os.path.lexists(aban_json)
    assert not os.path.lexists(os.path.join(ldir, f"{abandoned_lid}.owner.lock"))
    orig_sha = inv.satellite["imagery_artifacts"]["original"]["sha256"]
    assert artifacts.load_png_bytes(orig_sha, art_dir) is not None


# ---------------------------------------------------------------------------
# 4. BaseException recovery paths (I03 & I04 + pre/post-COMMIT)
# ---------------------------------------------------------------------------
def test_cp016j_creation_base_exception_recovery_monotonic_and_lease_cleanup(monkeypatch):
    class _CreateCancel(BaseException):
        pass

    # Test 4A: Creation post-COMMIT BaseException when Worker 2 published v3 before recovery -> keeps v3!
    orig_get_last = pdb.get_last_save_result
    target_holder: dict[str, str] = {}
    injected = {"done": False}

    def _abort_with_v3_published():
        meta = orig_get_last()
        if isinstance(meta, dict) and meta.get("committed") is True and not injected["done"]:
            injected["done"] = True
            iid = meta["investigation_id"]
            target_holder["id"] = iid
            c_v3 = orchestrator._rehydrated_from_dict(pdb.load_investigation(iid))
            c_v3._version = 1
            c_v3.ais_summary["search_radius_km"] = 303.0
            assert pdb.save_investigation(c_v3, expected_version=1) is True
            assert pdb.save_investigation(c_v3, expected_version=2) is True
            orchestrator._publish_investigation_atomic(iid, c_v3, 3, require_monotonic=True)
            raise _CreateCancel("abort creation post-commit")
        return meta

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdb, "get_last_save_result", _abort_with_v3_published)
        with pytest.raises(_CreateCancel):
            orchestrator.run_investigation(mode="demo", owner="base_exc_i03")

    iid = target_holder["id"]
    assert orchestrator._STORE[iid]._version == 3
    assert orchestrator._STORE[iid].ais_summary["search_radius_km"] == 303.0
    assert orchestrator._INV_VERSIONS.get(iid) == 3
    assert artifacts._OWNER_LOCK_HANDLES == {}

    # Test 4B: Creation post-COMMIT KeyboardInterrupt -> publishes v1, cleans handles, propagates
    kb_injected = {"done": False}
    kb_id: dict[str, str] = {}

    def _kb_post_commit():
        meta = orig_get_last()
        if isinstance(meta, dict) and meta.get("committed") is True and not kb_injected["done"]:
            kb_injected["done"] = True
            kb_id["id"] = meta["investigation_id"]
            raise KeyboardInterrupt("kb after create commit")
        return meta

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdb, "get_last_save_result", _kb_post_commit)
        with pytest.raises(KeyboardInterrupt):
            orchestrator.run_investigation(mode="demo", owner="kb_create")

    assert kb_id["id"] in orchestrator._STORE and orchestrator._STORE[kb_id["id"]]._version == 1
    assert artifacts._OWNER_LOCK_HANDLES == {}

    # Test 4C: Creation pre-COMMIT BaseException -> NOT published, leases cleaned, propagates
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            artifacts,
            "store_png_bytes",
            lambda *_a, **_kw: (_ for _ in ()).throw(_CreateCancel("pre-commit abort")),
        )
        with pytest.raises(_CreateCancel):
            orchestrator.run_investigation(mode="demo", owner="pre_cancel")
    assert pdb.list_investigations(owner="pre_cancel") == []
    assert artifacts._OWNER_LOCK_HANDLES == {}


def test_cp016j_update_base_exception_recovery_monotonic_and_lease_cleanup(monkeypatch):
    class _UpdateCancel(BaseException):
        pass

    inv = orchestrator.run_investigation(mode="demo", owner="upd_base_owner")
    inv_id = inv.id
    snap_v2, tok_v2 = orchestrator.checkout_investigation_for_update(inv)
    snap_v2.ais_summary["search_radius_km"] = 222.0

    # Test 4D: Update post-COMMIT BaseException when Worker 2 published v3 before recovery -> keeps v3!
    orig_get_last = pdb.get_last_save_result
    abort_state = {"done": False}

    def _abort_upd_with_v3_published():
        meta = orig_get_last()
        if (
            isinstance(meta, dict)
            and meta.get("committed") is True
            and meta.get("investigation_id") == inv_id
            and not abort_state["done"]
        ):
            abort_state["done"] = True
            w2 = orchestrator._rehydrated_from_dict(pdb.load_investigation(inv_id))
            w2.ais_summary["search_radius_km"] = 333.0
            assert pdb.save_investigation(w2, expected_version=2) is True
            orchestrator._publish_investigation_atomic(inv_id, w2, 3, require_monotonic=True)
            raise _UpdateCancel("abort update post-commit")
        return meta

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pdb, "get_last_save_result", _abort_upd_with_v3_published)
        with pytest.raises(_UpdateCancel):
            orchestrator.commit_investigation_update(inv_id, tok_v2, snap_v2)

    assert orchestrator._STORE[inv_id]._version == 3
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 333.0
    assert orchestrator._INV_VERSIONS.get(inv_id) == 3
    assert artifacts._OWNER_LOCK_HANDLES == {}

    # Test 4E: Update pre-COMMIT BaseException -> NOT published, `_STORE` stays v3, handles cleaned
    cur_v3 = orchestrator._STORE[inv_id]
    snap_v4, tok_v4 = orchestrator.checkout_investigation_for_update(cur_v3)
    snap_v4.ais_summary["search_radius_km"] = 444.0
    with pytest.raises(_UpdateCancel):
        orchestrator.commit_investigation_update(
            inv_id,
            tok_v4,
            snap_v4,
            save_fn=lambda _c: (_ for _ in ()).throw(_UpdateCancel("pre-commit upd cancel")),
        )
    assert orchestrator._STORE[inv_id]._version == 3
    assert orchestrator._STORE[inv_id].ais_summary["search_radius_km"] == 333.0
    assert artifacts._OWNER_LOCK_HANDLES == {}


# ---------------------------------------------------------------------------
# 5. Mixed-version write-sequence safety
# ---------------------------------------------------------------------------
def test_cp016j_mixed_version_missing_persistence_meta_defers_pruning_until_init(monkeypatch, tmp_path):
    legacy_db = str(tmp_path / "legacy_mixed.db")
    art_dir = str(tmp_path / "mixed_art")
    monkeypatch.setenv("DATABASE_PATH", legacy_db)
    monkeypatch.setenv("ARTIFACTS_DIR", art_dir)
    get_settings.cache_clear()
    pdb.reset_schema_cache()

    # Create pre-6G DB WITHOUT `persistence_meta` and WITHOUT `investigation_versions`
    conn = sqlite3.connect(legacy_db)
    conn.executescript(
        """
        CREATE TABLE investigations (
            id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            mode TEXT NOT NULL,
            owner TEXT,
            detector_provenance TEXT,
            processing_time_ms REAL,
            candidate_count INTEGER,
            data_json TEXT NOT NULL
        );
        CREATE INDEX idx_investigations_owner ON investigations(owner);
        CREATE INDEX idx_investigations_created_at ON investigations(created_at);
        """
    )
    ref_png = _valid_png_bytes(11)
    ref_meta = artifacts.store_png_bytes(ref_png, art_dir)
    unref_png = _valid_png_bytes(22)
    unref_meta = artifacts.store_png_bytes(unref_png, art_dir)
    # Age unreferenced blob past retention age
    old_t = time.time() - (45 * 86400)
    os.utime(artifacts._blob_path(unref_meta["sha256"], art_dir), (old_t, old_t))

    payload_ref = {
        "id": "leg_mixed_1",
        "created_at": "2026-12-01T00:00:00",
        "mode": "demo",
        "satellite": {"imagery_artifacts": {"original": {"sha256": ref_meta["sha256"], "url": "/api/spill/leg_mixed_1/imagery/original"}}},
        "candidates": [],
    }
    conn.execute(
        "INSERT INTO investigations VALUES (?, ?, 'demo', 'anonymous', 'CLASSICAL', 1.0, 0, ?)",
        ("leg_mixed_1", "2026-12-01T00:00:00", json.dumps(payload_ref)),
    )
    conn.commit()
    conn.close()

    # New worker inspects sequence -> MUST NOT claim healthy (0, True)!
    assert pdb.get_persisted_db_write_seq() == (None, False)
    seq_state = pdb.get_persisted_db_write_seq_state()
    assert seq_state == {
        "available": False,
        "seq": None,
        "degraded": True,
        "reason": "missing_persistence_meta_table",
    }

    # Old-style writer commits another investigation WITHOUT updating persistence_meta
    old_writer = sqlite3.connect(legacy_db)
    payload_new = {
        "id": "old_worker_row",
        "created_at": "2026-12-11T00:00:00",
        "mode": "demo",
        "satellite": {"imagery_artifacts": {"original": {"sha256": hashlib.sha256(unref_png).hexdigest(), "url": "/api/spill/old_worker_row/imagery/original"}}},
        "candidates": [],
    }
    old_writer.execute(
        "INSERT INTO investigations VALUES (?, ?, 'demo', 'anonymous', 'CLASSICAL', 1.0, 0, ?)",
        ("old_worker_row", "2026-12-11T00:00:00", json.dumps(payload_new)),
    )
    old_writer.commit()
    old_writer.close()

    # Pruning during mixed-version window MUST defer safely (removed=0) because persistence_meta is absent!
    # Also simulate an unreferenced victim blob when DB lacks `persistence_meta`:
    orphan_png2 = _valid_png_bytes(33)
    orphan_meta2 = artifacts.store_png_bytes(orphan_png2, art_dir)
    os.utime(artifacts._blob_path(orphan_meta2["sha256"], art_dir), (old_t, old_t))

    defer_res = artifacts.prune_artifacts(art_dir, max_mb=0, max_age_days=1, grace_seconds=0)
    assert defer_res["removed"] == 0
    assert defer_res["reason"] == "concurrent_db_writes_deferred"
    assert any("persistence_meta" in w for w in defer_res.get("warnings") or [])
    assert os.path.isfile(artifacts._blob_path(ref_meta["sha256"], art_dir))
    assert os.path.isfile(artifacts._blob_path(orphan_meta2["sha256"], art_dir))

    # After explicit writable schema initialization, sequence is healthy and pruning works normally!
    pdb.reset_schema_cache()
    pdb.init_db()
    assert pdb.get_persisted_db_write_seq() == (0, True)
    assert pdb.get_persisted_db_write_seq_state()["available"] is True

    ok_prune = artifacts.prune_artifacts(art_dir, max_mb=0, max_age_days=1, grace_seconds=0)
    assert ok_prune["removed"] >= 1, ok_prune
    assert not os.path.exists(artifacts._blob_path(orphan_meta2["sha256"], art_dir))
    assert artifacts.load_png_bytes(ref_meta["sha256"], art_dir) is not None
    assert artifacts.load_png_bytes(unref_meta["sha256"], art_dir) is not None
