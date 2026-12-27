"""A ship that leaves the search circle and comes back never stopped sending, so no gap may be reported."""
from datetime import datetime, timedelta

import app.ais.adapters as ais_adapters
from app.ais.adapters import read_ship_file
from app.ais.behavior import analyze_behavior
from app.ais.pipeline import SlickPath, match_ships
from app.ais.schema import AISRecord

NOON = datetime(2026, 1, 2, 12)
PATH = SlickPath.point(19.0, 71.0, NOON, 1.0)
HEADER = "MMSI,BaseDateTime,LAT,LON,SOG,COG,Heading,VesselName,VesselType,IMO\n"


def _out_and_back(silent=lambda minutes_before: False):
    """Every 10 minutes for 10 hours: near the slick, 80 km away in the middle, near it again."""
    records = []
    for before in range(0, 601, 10):
        if silent(before):
            continue
        outside = 180 < before < 420
        records.append(AISRecord(mmsi="419000111", timestamp=NOON - timedelta(minutes=before), lat=19.0 + (80 if outside else 40) / 111.195,
                                 lon=71.0, sog=4.0 if before <= 180 else 14.0, cog=90.0 if before <= 180 else 270.0, vessel_name="MV STEADY"))
    return records


def _track(records):
    [ship] = match_ships(records, PATH, 50.0, 12.0).trajectories
    return ship


def _through_a_file(records, tmp_path):
    path = tmp_path / "ships.csv"
    path.write_text(HEADER + "".join(f"{r.mmsi},{r.timestamp.isoformat()},{r.lat:.5f},{r.lon},{r.sog},{r.cog},,{r.vessel_name},Tanker,1\n" for r in records), encoding="utf-8")
    return read_ship_file(path, PATH, 50.0, 12.0)


def test_time_spent_outside_the_circle_is_not_a_gap(tmp_path):
    records = _out_and_back()
    for ship in (_track(records), _track(_through_a_file(records, tmp_path).records)):
        assert ship.max_gap_minutes == 10
        assert "AIS_GAP" not in {f.code for f in analyze_behavior(ship)}


def test_a_change_made_outside_the_circle_is_not_dated_to_the_return():
    # It slowed down and turned back 80 km away; at the return it had been steady for some time.
    records = _out_and_back()
    for r in records:
        if r.timestamp >= NOON - timedelta(minutes=300):
            r.sog, r.cog = 4.0, 90.0
    ship = _track(records)
    assert ship.speed_changes == [] and ship.course_changes == []


def test_a_real_silence_is_still_reported_inside_and_outside_the_circle(tmp_path):
    for silent in (lambda b: 0 < b < 170, lambda b: 210 < b < 380):
        records = _out_and_back(silent)
        for ship in (_track(records), _track(_through_a_file(records, tmp_path).records)):
            assert ship.max_gap_minutes == 170
            assert "AIS_GAP" in {f.code for f in analyze_behavior(ship)}


def test_only_positions_near_the_slick_are_compared_and_counted(tmp_path):
    records = _out_and_back()
    near = [r for r in records if r.lat < 19.5]
    m = match_ships(records, PATH, 50.0, 12.0)
    assert len(m.in_window) == len(near) == len(m.trajectories[0].points)
    file = _through_a_file(records + [AISRecord(mmsi="419000222", timestamp=NOON, lat=25.0, lon=71.0, vessel_name="MV FAR", sog=1, cog=1)], tmp_path)
    assert {r.mmsi for r in file.records} == {"419000111"} and file.total == len(records) + 1


def test_positions_far_from_the_slick_do_not_use_up_the_limit_but_have_one(tmp_path, monkeypatch):
    records = _out_and_back()
    monkeypatch.setattr(ais_adapters, "MAX_SHIP_POSITIONS", len(records) - 1)
    result = _through_a_file(records, tmp_path)
    assert result.records == [] and "too many positions" in result.not_covered
