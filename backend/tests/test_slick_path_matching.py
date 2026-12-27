"""A ship is compared with where the slick was at that hour, not only with the oldest point traced back."""
from datetime import datetime, timedelta

from app.ais.pipeline import SlickPath, match_ships
from app.ais.schema import AISRecord
from app.drift.model import destination_point
from app.scoring.attribution import rank_candidates

IMAGE_TIME = datetime(2026, 1, 2, 12)
SLICK_NOW = (19.0, 71.0)
OLDEST = destination_point(*SLICK_NOW, 270, 43)  # the slick drifted 43 km east in 24 hours
PATH = SlickPath.from_drift({
    "backward_track": [{"timestamp": (IMAGE_TIME - timedelta(hours=24)).isoformat(), "lat": OLDEST[0], "lon": OLDEST[1], "uncertainty_km": 14.0}],
    "observed": {"timestamp": IMAGE_TIME.isoformat(), "lat": SLICK_NOW[0], "lon": SLICK_NOW[1], "uncertainty_km": 0.8},
})


def _ship(name, centre, when, speed_kn, course=45, hours=2.5, minutes=10):
    steps = int(hours * 60 / minutes)
    records = []
    for k in range(-steps, steps + 1):
        lat, lon = destination_point(*centre, course if k >= 0 else course + 180, speed_kn * 1.852 * abs(k) * minutes / 60)
        records.append(AISRecord(mmsi=name, timestamp=when + timedelta(minutes=k * minutes), lat=lat, lon=lon, sog=speed_kn,
                                 cog=course, vessel_name=name, vessel_type="Cargo", imo="1"))
    return records


def _rank(records, radius=50.0, window=12.0):
    m = match_ships(records, PATH, radius, window)
    return rank_candidates(m.trajectories, radius, window), m


def test_the_ship_that_crossed_the_slick_beats_one_anchored_far_away():
    when = IMAGE_TIME - timedelta(hours=3)
    lat, lon, _ = PATH.at(when)
    anchored = destination_point(*OLDEST, 200, 40)
    ranked, _ = _rank(_ship("CROSSED", (lat, lon), when, 12) + _ship("ANCHORED", anchored, IMAGE_TIME - timedelta(hours=24), 0.1, hours=11))
    assert [c.vessel_name for c in ranked] == ["CROSSED", "ANCHORED"]
    assert ranked[0].final_score > 70 and ranked[1].final_score < 30
    assert ranked[0].min_distance_km < 1


def test_the_right_place_at_the_wrong_hour_is_a_weak_match():
    # In the slick's oldest position, but 21 hours after the slick had left it.
    late = _ship("LATE", OLDEST, IMAGE_TIME - timedelta(hours=1.5), 0.5, hours=1)
    ranked, _ = _rank(late)
    assert ranked[0].min_distance_km > 35 and ranked[0].final_score < 30


def test_a_far_ship_is_never_said_to_cross_the_slick():
    ranked, _ = _rank(_ship("FAR", destination_point(*OLDEST, 200, 40), IMAGE_TIME - timedelta(hours=24), 0.1, hours=11))
    text = " ".join(ranked[0].evidence_summary)
    assert "crosses" not in text and "weak match" in text


def test_a_closer_pass_always_scores_higher():
    when = IMAGE_TIME - timedelta(hours=12)
    lat, lon, _ = PATH.at(when)
    scores = [_rank(_ship("S", destination_point(lat, lon, 135, km), when, 12))[0][0].final_score for km in (0, 2, 5, 10, 20, 30, 40)]
    assert scores == sorted(scores, reverse=True) and scores[0] > 2 * scores[-1]


def test_positions_after_the_image_are_not_compared():
    ranked, m = _rank(_ship("AFTER", SLICK_NOW, IMAGE_TIME + timedelta(hours=4), 10))
    assert ranked == [] and m.window_end == IMAGE_TIME
    assert "after the image" in m.excluded[0]["reason"]


def test_the_slick_position_is_interpolated_and_held_at_the_ends():
    lat, lon, unc = PATH.at(IMAGE_TIME - timedelta(hours=12))
    assert abs(lon - (OLDEST[1] + SLICK_NOW[1]) / 2) < 1e-6 and abs(unc - 7.4) < 1e-6
    assert PATH.at(IMAGE_TIME - timedelta(hours=40))[:2] == OLDEST
    assert PATH.hours_outside(IMAGE_TIME - timedelta(hours=30)) == 6
