import os
import sys
import warnings

sys.path.insert(0, os.path.dirname(__file__))

# Historical note: this codebase no longer imports scikit-image anywhere
# (see app/satellite/geometry_utils.py, a pure NumPy/SciPy reimplementation
# of the handful of skimage functions the pipeline used). This warning
# filter is a leftover from when it did and is kept only in case a
# dependency of a dependency still emits it; harmless either way.
warnings.filterwarnings("ignore", message=".*min_size.*deprecated.*", category=FutureWarning)

import pytest


@pytest.fixture(autouse=True)
def _reset_caches_after_monkeypatch():
    """Runs outside `monkeypatch` so cached settings and in-memory stores are
    always cleared AFTER `monkeypatch` restores environment variables."""
    from app.config import get_settings
    from app.investigation import orchestrator
    from app.login_throttle import reset_login_throttle
    from app.ml import detector as _ml_detector
    from app.persistence import db as _db

    orchestrator._STORE.clear()
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        orchestrator._INV_VERSIONS.clear()
    get_settings.cache_clear()
    reset_login_throttle()
    if "app.main" in sys.modules:
        sys.modules["app.main"].reset_public_rate_limiters()
    _db.reset_schema_cache()
    if _ml_detector._engine is None or not getattr(_ml_detector._engine, "available", True) or _ml_detector._engine_initially_failed:
        _ml_detector.reset_ml_engine()
    yield
    orchestrator._STORE.clear()
    with orchestrator._INV_UPDATE_LOCKS_GUARD:
        orchestrator._INV_VERSIONS.clear()
    get_settings.cache_clear()
    reset_login_throttle()
    if "app.main" in sys.modules:
        sys.modules["app.main"].reset_public_rate_limiters()
    _db.reset_schema_cache()
    if _ml_detector._engine is None or not getattr(_ml_detector._engine, "available", True) or _ml_detector._engine_initially_failed:
        _ml_detector.reset_ml_engine()


@pytest.fixture(autouse=True)
def _isolated_database(tmp_path, monkeypatch):
    """Section 6/12: every test gets its own throwaway SQLite file under
    pytest's tmp_path, never the real backend/data/app.db a locally-running
    instance would use. This is what makes persistence genuinely testable
    (a test can save, "restart" by clearing the in-memory store, and reload
    from this exact file) without ever touching a hardcoded path or leaving
    generated database files behind for the packaged ZIP to pick up."""
    from concurrent.futures import wait

    from app.config import get_settings
    from app.persistence import db as _db
    from app.persistence import jobs as _jobs

    db_path = str(tmp_path / "test_app.db")
    monkeypatch.setenv("DATABASE_PATH", db_path)
    monkeypatch.setenv("DATASET_ROOT", str(tmp_path / "test_zenodo_sar"))
    get_settings.cache_clear()
    _db.reset_schema_cache()
    earlier = set(_jobs._JOBS)
    yield
    # A job is visibly finished just before its last database write, which must not reach the real database.
    wait([job._future for key, job in list(_jobs._JOBS.items()) if key not in earlier and job._future], timeout=10)
    get_settings.cache_clear()


# The real, default backend/data/app.db path (mirrors app/config.py's own
# `database_path` default - not imported from there directly, since that
# resolution only runs with DATABASE_PATH unset, which every test's own
# `_isolated_database` fixture above deliberately prevents for the
# duration of the test itself; this is evaluated once, here, before any
# test has had a chance to touch the environment).
_REAL_DEFAULT_DB_PATH = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "data", "app.db")
)


@pytest.fixture(scope="session", autouse=True)
def _guard_real_database_untouched():
    """Session-wide regression guard, independent of and in addition to
    `_isolated_database` above: records whether the REAL local
    backend/data/app.db exists (and its mtime, if so) before the entire
    test session runs anything, and asserts at the very end that nothing
    changed - a test that manages to create or modify it despite the
    per-test isolation fixture (e.g. a classmethod-based setup hook like
    `TestNewExportEndpoints.setup_class` used to be, which runs before any
    function-scoped fixture including `_isolated_database`) fails the
    WHOLE session loudly, rather than silently leaving a real file behind
    for the next `git status` or packaged ZIP to find."""
    existed_before = os.path.exists(_REAL_DEFAULT_DB_PATH)
    mtime_before = os.path.getmtime(_REAL_DEFAULT_DB_PATH) if existed_before else None
    yield
    existed_after = os.path.exists(_REAL_DEFAULT_DB_PATH)
    mtime_after = os.path.getmtime(_REAL_DEFAULT_DB_PATH) if existed_after else None
    assert existed_after == existed_before and mtime_after == mtime_before, (
        f"A test created or modified the REAL local database at "
        f"{_REAL_DEFAULT_DB_PATH!r} instead of using the isolated tmp_path "
        f"database every test should get from the autouse _isolated_database "
        f"fixture above. This almost always means some test's database "
        f"access happened before that fixture's setup ran - e.g. inside a "
        f"classmethod-based setup_class/setup_module hook, which pytest "
        f"runs before any function-scoped (including autouse) fixture."
    )



@pytest.fixture
def freeze_deadline_clock_until(monkeypatch):
    """Holds time.monotonic() still until the returned resume() is called from a test's gated stage.

    Processing deadlines are monotonic, so a short deadline can then only expire inside that stage,
    however slow the machine is; real waits (locks, Event.wait) and wall-clock timestamps are unaffected."""
    import threading
    import time

    real = time.monotonic
    start = real()
    state = {"offset": None}
    lock = threading.Lock()

    def fake_monotonic():
        offset = state["offset"]
        return start if offset is None else real() - offset

    def resume():
        with lock:
            if state["offset"] is None:
                state["offset"] = real() - start

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    return resume
