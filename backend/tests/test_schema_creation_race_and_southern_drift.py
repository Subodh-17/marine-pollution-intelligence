"""Two processes starting on a new SQLite file, and the wind deflection south of the equator."""
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

import pytest

from app.config import get_settings
from app.drift import model
from app.environment.adapters import EnvironmentConditions
from app.persistence import db


def _half_created_db(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = WAL;")  # writes the header: the file now exists without tables
    conn.close()
    assert os.path.getsize(path) > 0


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "new.db")
    monkeypatch.setenv("DATABASE_PATH", path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    get_settings.cache_clear()
    yield path
    get_settings.cache_clear()


def test_start_up_waits_for_another_process_that_is_creating_the_tables(db_path):
    _half_created_db(db_path)

    def other_process():
        time.sleep(0.2)
        conn = sqlite3.connect(db_path)
        conn.executescript(db._SCHEMA)
        conn.close()

    t = threading.Thread(target=other_process)
    t.start()
    try:
        db.init_db()
    finally:
        t.join()
    assert db.list_investigations(limit=5) == []


def test_an_old_database_without_tables_is_refused_at_once(db_path):
    _half_created_db(db_path)
    old = time.time() - 3600
    os.utime(db_path, (old, old))
    t0 = time.monotonic()
    with pytest.raises(db.PersistenceError, match="empty schema"):
        with db._connect_sqlite():
            pass
    assert time.monotonic() - t0 < db.SCHEMA_CREATION_WAIT_SECONDS


@pytest.mark.parametrize("lat,moves_north", [(15.0, False), (-15.0, True)])
def test_wind_drift_turns_right_in_the_north_and_left_in_the_south(monkeypatch, lat, moves_north):
    west_wind = EnvironmentConditions(wind_speed_ms=10.0, wind_dir_deg=270.0, current_speed_ms=0.0, current_dir_deg=0.0,
                                      wave_height_m=1.0, source="TEST_FIXTURE")
    monkeypatch.setattr(model, "resolve_environment_conditions", lambda *a, **k: west_wind)
    result = model.run_drift(lat, 60.0, datetime(2026, 8, 28, 6, 0, tzinfo=timezone.utc))
    end = result.forward_track[-1]
    assert end.lon > 60.0
    assert (end.lat > lat) is moves_north
    assert result.wind_deflection_deg == (-15.0 if moves_north else 15.0)
