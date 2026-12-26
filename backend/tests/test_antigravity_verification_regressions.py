"""Regression tests for defects found during Antigravity independent verification."""
from datetime import datetime, timedelta, timezone

import pytest

from app.ais import adapters as ais_adapters
from app.ais.adapters import GenericCSVAISAdapter, MarineCadastreAISAdapter
from app.ais.pipeline import SlickPath, match_ships
from app.ais.schema import AISRecord
from app.main import _public_artifact_warning, _sanitize_public_artifact_summary
from app.scoring.attribution import score_candidate


def _write_csv(tmp_path, name, rows):
    path = tmp_path / name
    lines = ["MMSI,BaseDateTime,LAT,LON,SOG,COG"]
    for i in range(rows):
        lines.append(f"123456789,2026-01-01T00:00:{i % 60:02d},19.0,71.0,5.0,90.0")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def test_csv_adapters_enforce_row_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(ais_adapters, "MAX_CSV_ROWS_SCANNED", 5)
    path = _write_csv(tmp_path, "too_many.csv", 6)

    with pytest.raises(ValueError, match="more than 5 rows"):
        GenericCSVAISAdapter().read(path)
    with pytest.raises(ValueError, match="more than 5 rows"):
        MarineCadastreAISAdapter().read(path)


def test_public_artifact_summary_uses_allowlist_when_auth_disabled():
    raw = {
        "status": "DEGRADED_INTEGRITY",
        "durable": True,
        "decoupling_active": True,
        "retention_blocked": True,
        "integrity_mode": "metadata_cached",
        "over_capacity": False,
        "long_lived_owner_pins": 1,
        "owner_lock_probe_errors": 0,
        "offending_investigation_id": "secret-inv-42",
        "offending_lease_file": "lease_pid_999.json",
        "referenced_count": 123,
        "total_bytes": 999999,
        "audit_ms": 12.3,
        "warnings": ["/var/data/artifacts/secret"],
        "reason": "raw path /var/data/artifacts/leak",
    }
    sanitized = _sanitize_public_artifact_summary(raw, auth_enabled=False)
    for leaked in (
        "offending_investigation_id",
        "offending_lease_file",
        "referenced_count",
        "total_bytes",
        "audit_ms",
        "warnings",
        "reason",
    ):
        assert leaked not in sanitized
    assert sanitized["long_lived_owner_pins"] == 1
    assert sanitized["warning"] == "long_lived_owner_lease_active"

    assert _public_artifact_warning({"reason": "/etc/passwd leak"}) is None
    assert _public_artifact_warning({"reason": "in_memory_reference_lookup_failed"}) == "in_memory_reference_lookup_failed"


def test_slick_path_rejects_empty_drift():
    with pytest.raises(ValueError, match="no positions"):
        SlickPath.from_drift({})


def test_slick_path_normalizes_mixed_naive_and_aware_timestamps():
    t0 = datetime(2026, 1, 1, 12, 0)
    t1 = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    path = SlickPath.from_drift({
        "backward_track": [{"timestamp": t0.isoformat(), "lat": 19.0, "lon": 70.5, "uncertainty_km": None}],
        "observed": {"timestamp": t1.isoformat(), "lat": 19.0, "lon": 71.0, "uncertainty_km": 1.0},
    })
    assert path.start == t0
    assert path.end == t1.replace(tzinfo=None)
    lat, lon, unc = path.at(datetime(2026, 1, 2, 0, 0, tzinfo=timezone.utc))
    assert lat == pytest.approx(19.0)
    assert lon == pytest.approx(70.75)
    assert unc == pytest.approx(3.0)


def test_slick_path_interpolates_across_antimeridian():
    t0 = datetime(2026, 1, 1, 0, 0)
    t1 = t0 + timedelta(hours=24)
    path = SlickPath(((t0, 10.0, 179.5, 5.0), (t1, 10.0, -179.5, 5.0)))
    mid_lat, mid_lon, _ = path.at(t0 + timedelta(hours=12))
    assert mid_lat == pytest.approx(10.0)
    assert abs(mid_lon) == pytest.approx(180.0, abs=1e-6)


def test_score_candidate_handles_zero_and_none_uncertainty():
    t = datetime(2026, 1, 2, 12, 0)
    for unc in (0.0, None):
        path = SlickPath.point(19.0, 71.0, t, unc)
        rec = AISRecord(mmsi="123456789", timestamp=t, lat=19.0, lon=71.0, sog=5.0, cog=90.0)
        matched = match_ships([rec], path, 50.0, 12.0)
        cand = score_candidate(matched.trajectories[0])
        assert 0.0 <= cand.final_score <= 100.0
        # Also test non-zero distance branch with zero/None uncertainty
        rec_far = AISRecord(mmsi="987654321", timestamp=t, lat=19.1, lon=71.0, sog=5.0, cog=90.0)
        matched_far = match_ships([rec_far], path, 50.0, 12.0)
        cand_far = score_candidate(matched_far.trajectories[0])
        assert 0.0 <= cand_far.final_score <= 100.0
