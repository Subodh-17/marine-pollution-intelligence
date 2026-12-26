"""The origin regions: checked against cases whose answer is known without the model."""
import json
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from app.drift import ensemble, model
from app.drift.model import destination_point, run_drift

WHEN = datetime(2026, 8, 28, 6, tzinfo=timezone.utc)


def _env(monkeypatch, wind=10.0, wind_from=270.0, current=0.5, current_to=0.0):
    env = SimpleNamespace(wind_speed_ms=wind, wind_dir_deg=wind_from, current_speed_ms=current, current_dir_deg=current_to, source="TEST", coverage_status="FULL_METOCEAN")
    monkeypatch.setattr(model, "resolve_environment_conditions", lambda *a, **k: env)


def _offset(p, lat, lon):
    return (p[1] - lon) * ensemble.KM_PER_DEG * math.cos(math.radians(lat)), (p[0] - lat) * ensemble.KM_PER_DEG


def _limits(monkeypatch, **values):
    for name, v in {"WIND_FACTOR_RANGE": (.03, .03), "DEFLECTION_RANGE_DEG": (15, 15), "CURRENT_ERROR_MS": 0.0, "WIND_ERROR_MS": 0.0, "DIFFUSION_M2S": 0.0, **values}.items():
        monkeypatch.setattr(ensemble, name, v)


def test_main_track_matches_the_exact_answer_for_steady_wind_and_current(monkeypatch):
    _env(monkeypatch)
    r = run_drift(0.0, 70.0, WHEN, backward_hours=(24,), forward_hours=(24,))
    # 0.5 m/s north, plus 0.3 m/s towards east turned 15 degrees right
    east, north = 0.3 * math.cos(math.radians(15)) * 86.4, (0.5 - 0.3 * math.sin(math.radians(15))) * 86.4
    for p, sign in ((r.forward_track[0], 1), (r.backward_track[0], -1)):
        assert _offset((p.lat, p.lon), 0.0, 70.0) == pytest.approx((sign * east, sign * north), abs=0.05)


def test_without_unknowns_the_region_is_the_slick_itself(monkeypatch):
    _env(monkeypatch); _limits(monkeypatch)
    p = run_drift(19.0, 71.0, WHEN, slick_radius_km=5).backward_track[0]
    assert p.uncertainty_km == pytest.approx(5 * math.sqrt(.9), rel=.02)          # even disc: 90% of its area lies within r*sqrt(0.9)


def test_diffusion_alone_spreads_by_the_textbook_amount(monkeypatch):
    _env(monkeypatch); _limits(monkeypatch, DIFFUSION_M2S=10.0)
    p = run_drift(19.0, 71.0, WHEN, slick_radius_km=0.1).backward_track[0]
    sigma = math.sqrt(2 * 10 * 86400) / 1000
    assert p.uncertainty_km == pytest.approx(sigma * math.sqrt(-2 * math.log(.1)), rel=.05)
    assert p.region_90_km2 == pytest.approx(math.pi * -2 * math.log(.1) * sigma ** 2, rel=.08)


def test_a_constant_current_error_grows_in_proportion_to_time(monkeypatch):
    _env(monkeypatch); _limits(monkeypatch, CURRENT_ERROR_MS=0.1)
    track = {p.t_offset_hours: p.uncertainty_km for p in run_drift(19.0, 71.0, WHEN, slick_radius_km=0.1).backward_track}
    assert track[-24] == pytest.approx(0.1 * 86.4 * math.sqrt(-2 * math.log(.1)), rel=.05)
    assert track[-24] / track[-12] == pytest.approx(2, rel=.02)


@pytest.mark.parametrize("lat", [19.0, -19.0])
def test_regions_hold_the_stated_share_and_stretch_along_the_wind(monkeypatch, lat):
    _env(monkeypatch, wind=15.0)
    r = run_drift(lat, 71.0, WHEN)
    ens = ensemble.Ensemble(model.START_RADIUS_KM, .03, 15.0 if lat > 0 else -15.0)
    p = r.backward_track[0]
    o = ens.offsets_km(-1, 86400, (15.0 * 86400, 0.0))
    for poly, share in ((p.region_50, .5), (p.region_90, .9)):
        q = np.array([_offset(v, p.lat, p.lon) for v in poly]); a, b = q, np.roll(q, -1, axis=0)
        cross = (b[:, 0] - a[:, 0])[None] * (o[:, 1:2] - a[:, 1]) - (b[:, 1] - a[:, 1])[None] * (o[:, 0:1] - a[:, 0])
        assert np.mean((cross > 0).all(1) | (cross < 0).all(1)) == pytest.approx(share, abs=.02)
    q = np.array([_offset(v, p.lat, p.lon) for v in p.region_90])
    assert np.ptp(q[:, 0]) > np.ptp(q[:, 1])                                      # wind blows from the west
    assert p.region_90_km2 > p.region_50_km2 > 0


def test_missing_currents_widen_the_region_and_results_repeat(monkeypatch):
    _env(monkeypatch)
    known = run_drift(19.0, 71.0, WHEN)
    assert run_drift(19.0, 71.0, WHEN).backward_track[0] == known.backward_track[0]
    _env(monkeypatch, current=None)
    blind = run_drift(19.0, 71.0, WHEN)
    assert blind.backward_track[0].uncertainty_km > 2 * known.backward_track[0].uncertainty_km
    assert (known.ensemble["hours_without_current"], blind.ensemble["hours_without_current"]) == (0, 24) and not blind.ensemble["validated_against_drifters"]


def test_hours_without_currents_count_as_unknown_even_when_the_image_hour_has_them(monkeypatch):
    _env(monkeypatch, current=None)
    blind = run_drift(19.0, 71.0, WHEN).backward_track[0].uncertainty_km
    full, bare = (SimpleNamespace(wind_speed_ms=10.0, wind_dir_deg=270.0, current_speed_ms=c, current_dir_deg=0.0, source="TEST", coverage_status="FULL_METOCEAN") for c in (.5, None))
    monkeypatch.setattr(model, "resolve_environment_conditions", lambda lat, lon, t, **k: full if t == WHEN else bare)
    r = run_drift(19.0, 71.0, WHEN)
    assert r.backward_track[0].uncertainty_km == pytest.approx(blind, rel=.02) and r.ensemble["hours_without_current"] == 23.5


def test_a_wide_range_keeps_ships_in_the_search_but_earns_them_nothing(monkeypatch):
    from app.ais.pipeline import SlickPath
    from app.scoring.attribution import _trajectory_consistency_fraction
    path = SlickPath(((WHEN.replace(tzinfo=None), 19.0, 71.0, 58.0),))
    ship = lambda km: SimpleNamespace(timestamp=WHEN.replace(tzinfo=None), lat=19.0 + km / ensemble.KM_PER_DEG, lon=71.0)
    assert path.is_near(ship(55), 50) and not path.is_near(ship(60), 50)
    score = lambda km, unc: _trajectory_consistency_fraction(SimpleNamespace(min_distance_km=km, uncertainty_km=unc, known_range_km=None))[0]
    assert score(45, 58) == score(45, 23) == 0 and score(30, 58) == score(30, 23) and score(5, 23) == 1


def test_missing_currents_do_not_raise_a_ship_score(monkeypatch):
    from app.ais.adapters import AISRecord
    from app.ais.pipeline import SlickPath, match_ships
    from app.scoring.attribution import rank_candidates
    def score(current):
        _env(monkeypatch, wind=5.0, current=current)
        drift = json.loads(json.dumps(run_drift(19.0, 71.0, WHEN, slick_radius_km=1.0), default=vars))
        path = SlickPath.from_drift(drift)
        when = WHEN.replace(tzinfo=None) - timedelta(hours=6)
        lat, lon, unc = path.at(when)
        ships = [AISRecord(mmsi="419000001", timestamp=when + timedelta(minutes=m), lat=lat + 12 / ensemble.KM_PER_DEG, lon=lon, sog=8.0, cog=180.0, source="TEST") for m in (-10, 0)]
        return rank_candidates(match_ships(ships, path, 50, 2).trajectories)[0].final_score, unc
    (known, narrow), (blind, wide) = score(.2), score(None)
    assert wide > 2 * narrow and 0 < blind <= known


def test_weather_reused_from_the_image_hour_is_said_and_widens_the_origin_only_where_it_was_used(monkeypatch):
    _env(monkeypatch)
    complete, answer = run_drift(19.0, 71.0, WHEN), model.resolve_environment_conditions
    def failing(after):
        def resolve(lat, lon, t, **k):
            if (t > WHEN if after else t < WHEN):
                raise RuntimeError("no answer")
            return answer(lat, lon, t, **k)
        monkeypatch.setattr(model, "resolve_environment_conditions", resolve)
        return run_drift(19.0, 71.0, WHEN)
    back, ahead = failing(after=False), failing(after=True)
    assert back.probable_origin.uncertainty_km > 2 * complete.probable_origin.uncertainty_km and back.ensemble["hours_without_current"] == 23.5
    assert ahead.probable_origin == complete.probable_origin and ahead.ensemble["hours_without_current"] == 0
    for r, said in ((complete, False), (back, True), (ahead, True)):
        assert any("did not answer for some hours" in n for n in r.notes) is said


def test_regions_stay_valid_across_the_date_line(monkeypatch):
    _env(monkeypatch, current=1.0, current_to=270.0)
    p = run_drift(10.0, 179.45, WHEN).backward_track[0]
    assert p.lon < 0 and np.ptp([v[1] for v in p.region_90]) < 2 and any(v[1] < -180 for v in p.region_90)   # one piece, not a band around the world
    assert destination_point(p.lat, p.lon, 0, 1)[0] > p.lat


def test_summarize_rejects_non_finite_offsets() -> None:
    import numpy as np
    import pytest
    from app.drift.ensemble import summarize

    with pytest.raises(ValueError, match="Non-finite"):
        summarize(np.array([[np.nan, 0.0], [1.0, 2.0]]), 10.0, 72.0)
    with pytest.raises(ValueError, match="Non-finite"):
        summarize(np.array([[np.inf, 0.0], [1.0, 2.0]]), 10.0, 72.0)


def test_origin_regions_report_skips_none_areas() -> None:
    from app.reports.generator import _origin_regions

    assert _origin_regions({"ensemble": {"members": 10}, "probable_origin": {"region_50_km2": None, "region_90_km2": None}}) == ""


def test_scoring_explanation_matches_capped_useful_range() -> None:
    from types import SimpleNamespace
    from app.scoring.attribution import _trajectory_consistency_fraction

    traj = SimpleNamespace(min_distance_km=40.0, uncertainty_km=58.0, known_range_km=15.0)
    frac, explanation = _trajectory_consistency_fraction(traj)
    assert frac == 0.0
    assert "outside" in explanation and "15.0 km" in explanation


def test_a_very_large_slick_keeps_its_size_and_an_unusable_size_gets_the_usual_one(monkeypatch):
    _env(monkeypatch)
    assert run_drift(19.0, 71.0, WHEN, slick_radius_km=150.0).observed.uncertainty_km == 150.0   # a cap would understate where the oil can have been
    for unusable in (None, 0.0, -5.0, float("nan"), float("inf")):
        assert run_drift(19.0, 71.0, WHEN, slick_radius_km=unusable).observed.uncertainty_km == model.START_RADIUS_KM


def test_the_range_with_known_currents_follows_the_same_times_as_the_position():
    from datetime import timedelta
    from app.ais.pipeline import SlickPath
    row = lambda h, unc, known: {"timestamp": (WHEN - timedelta(hours=h)).isoformat(), "lat": 19.0, "lon": 71.0, "uncertainty_km": unc, "uncertainty_if_known_km": known}
    path = SlickPath.from_drift({"backward_track": [row(24, 60.0, 20.0), row(12, 30.0, 10.0)], "observed": row(0, 2.0, None)})
    for hours, known in ((30, 20.0), (24, 20.0), (18, 15.0), (12, 10.0), (6, 6.0), (0, 2.0), (-3, 2.0)):
        assert path.known_range_km(WHEN - timedelta(hours=hours)) == known
