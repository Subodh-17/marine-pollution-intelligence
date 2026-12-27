"""Ships from the user's own file may be compared with an uploaded image only when the file covers the place and
time of the slick's estimated origin. Otherwise the answer is "not run", with the reason and without a ship name."""
from __future__ import annotations

import io
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import numpy as np
import pytest
import tifffile
from fastapi.testclient import TestClient

import app.ais.adapters as ais_adapters
import app.drift.model as drift_model
import app.investigation.orchestrator as orch
from app.ais.adapters import GenericCSVAISAdapter
from app.ais.pipeline import SlickPath, match_ships
from app.environment.adapters import EnvironmentDataUnavailable, SyntheticEnvironmentAdapter
from app.investigation.policy import STATUS_NO_AIS, STATUS_PERMITTED
from app.main import app
from app.scoring.attribution import rank_candidates

OIL = os.path.join(os.path.dirname(__file__), "..", "data", "sample_sar", "demo_oil_scene_03.tif")
POSITION = [(33550, "d", 3, (0.0002, 0.0002, 0.0), True), (33922, "d", 6, (0, 0, 0, 71.0, 19.0, 0.0), True),
            (34735, "H", 12, (1, 1, 0, 2, 1024, 0, 1, 2, 2048, 0, 1, 4326), True)]
TAKEN = "2019-01-01T05:12Z"
HEADER = "MMSI,BaseDateTime,LAT,LON,SOG,COG,Heading,VesselName,VesselType,IMO\n"


@pytest.fixture(scope="module")
def image():
    buffer = io.BytesIO()
    arr = np.ascontiguousarray(np.moveaxis(tifffile.imread(OIL).astype("float32"), -1, 0))
    tifffile.imwrite(buffer, arr, photometric="minisblack", planarconfig="separate", extratags=POSITION)
    return buffer.getvalue()


def _use_simulated_weather(monkeypatch):
    def fake(lat, lon, when, **_):
        return SyntheticEnvironmentAdapter().fetch(lat, lon, when)
    monkeypatch.setattr(orch, "resolve_environment_conditions", fake)
    monkeypatch.setattr(drift_model, "resolve_environment_conditions", fake)


@pytest.fixture(autouse=True)
def weather(monkeypatch):
    _use_simulated_weather(monkeypatch)


def _upload(image, ships=None, status=200, name="ships.csv", **params):
    files = {"file": ("scene.tif", image, "image/tiff")}
    if ships is not None:
        files["ais_file"] = (name, ships, "text/csv")
    r = TestClient(app).post("/api/satellite/upload", files=files,
                             params={"channel_order": "VH,VV", "observed_time": TAKEN, **params})
    assert r.status_code == status, r.text[:300]
    return r


_ORIGIN: list = []


@pytest.fixture
def origin(image, weather):
    if not _ORIGIN:  # not a module fixture: that would run before each test gets its own database
        point = _upload(image).json()["drift"]["probable_origin"]
        _ORIGIN.append((point["lat"], point["lon"], datetime.fromisoformat(point["timestamp"])))
    return _ORIGIN[0]


def _track(origin, name="MV YOUR SHIP", mmsi="419000111", north=0.0, hours=0.0):
    lat, lon, when = origin
    return "".join(
        f"{mmsi},{(when + timedelta(hours=hours, minutes=10 * i)):%Y-%m-%dT%H:%M:%S},{lat + north:.5f},{lon + i * 0.02:.5f},10,90,90,{name},Tanker,9444555\n"
        for i in range(-3, 4))


def _assert_not_run(body, text, reason):
    ais, gate = body["ais_summary"], body["satellite"]["attribution_gating"]
    assert body["candidates"] == [] and ais["excluded_vessels"] == []
    assert (ais["ais_source"], ais["unique_vessels_in_window"]) == ("NOT_RUN", 0)
    assert gate["gated"] is True
    assert reason in ais["reference_dataset"]
    assert "MV YOUR SHIP" not in text and "419000111" not in text
    report = TestClient(app).get(f"/api/report/{body['id']}").json()["markdown"]
    assert reason in report
    assert "MV YOUR SHIP" not in report and "419000111" not in report


def test_a_file_that_covers_the_place_and_time_gives_a_ranking(image, origin):
    ships = HEADER + _track(origin) + _track(origin, "MV OTHER DAY", "419000222", hours=40)
    r = _upload(image, ships)
    body = r.json()
    assert body["satellite"]["attribution_gating"]["status"] == STATUS_PERMITTED
    assert [c["vessel_name"] for c in body["candidates"]] == ["MV YOUR SHIP"]
    ais = body["ais_summary"]
    assert (ais["ais_source"], ais["total_raw_records"], ais["within_spatial_filter"], ais["within_final_filter"]) == (
        "USER_UPLOADED_CSV", 14, 14, 7)
    assert "MV OTHER DAY" not in r.text
    report = TestClient(app).get(f"/api/report/{body['id']}").json()["markdown"]
    assert "a lead, not proof" in report and "your ship file" in report.lower()

    # A saved case keeps its ranking when it is read back from the database.
    orch._STORE.pop(body["id"], None)
    again = TestClient(app).get(f"/api/spill/{body['id']}").json()
    assert [c["vessel_name"] for c in again["candidates"]] == ["MV YOUR SHIP"]
    assert again["satellite"]["attribution_gating"]["gated"] is False


@pytest.mark.parametrize("where,reason", [
    ({"north": 5.0}, "does not cover this place"),
    ({"hours": 40}, "does not cover this time"),
    (None, "no usable positions"),
])
def test_a_file_that_does_not_cover_the_slick_names_no_ship(image, origin, where, reason):
    r = _upload(image, HEADER + (_track(origin, **where) if where else ""))
    body = r.json()
    assert body["satellite"]["attribution_gating"]["status"] == STATUS_NO_AIS
    assert reason in body["satellite"]["attribution_gating"]["reason"]
    _assert_not_run(body, r.text, reason)


@pytest.mark.parametrize("name,content", [
    ("ships.csv", b""),
    ("ships.csv", b"name,speed\nMV YOUR SHIP,10\n"),
    ("ships.xlsx", b"PK\x03\x04"),
])
def test_an_unreadable_ship_file_is_refused_before_the_image_is_checked(image, monkeypatch, name, content):
    monkeypatch.setattr("app.main.run_investigation", lambda **_: pytest.fail("the image was checked"))
    assert "ship" in _upload(image, content, status=400, name=name).json()["detail"].lower()


def test_unknown_image_time_names_no_ship(image, origin):
    r = _upload(image, HEADER + _track(origin), observed_time=None)
    _assert_not_run(r.json(), r.text, "time is unknown")


def test_without_weather_there_is_no_origin_to_compare_with(image, origin, monkeypatch):
    def none(*_, **__):
        raise EnvironmentDataUnavailable("offline")
    monkeypatch.setattr(orch, "resolve_environment_conditions", none)
    r = _upload(image, HEADER + _track(origin))
    _assert_not_run(r.json(), r.text, "origin could not be estimated")


def test_a_scene_without_a_firm_oil_verdict_names_no_ship(image, origin):
    r = _upload(image, HEADER + _track(origin), detector="classical")
    assert r.json()["satellite"]["attribution_gating"]["status"] not in (STATUS_PERMITTED, STATUS_NO_AIS)
    _assert_not_run(r.json(), r.text, "Your ship file was not compared")


def test_each_case_uses_only_its_own_file(image, origin):
    client = TestClient(app)
    client.post("/api/ais/upload", files={"file": ("x.csv", HEADER + _track(origin, "MV SHARED SLOT", "419000999"), "text/csv")})
    files = [HEADER + _track(origin, "MV FIRST", "419000001"), HEADER + _track(origin, "MV SECOND", "419000002"), None]

    def run(ships):
        for _ in range(60):
            kind = {"file": ("scene.tif", image, "image/tiff"), **({"ais_file": ("s.csv", ships, "text/csv")} if ships else {})}
            r = TestClient(app).post("/api/satellite/upload", files=kind, params={"channel_order": "VH,VV", "observed_time": TAKEN})
            if r.status_code != 429:
                return r.json()
            time.sleep(0.5)

    with ThreadPoolExecutor(3) as pool:
        first, second, none = pool.map(run, files)
    assert [[c["vessel_name"] for c in b["candidates"]] for b in (first, second, none)] == [["MV FIRST"], ["MV SECOND"], []]


@pytest.mark.parametrize("endpoint", ["/api/ais/analyze", "/api/attribution/analyze"])
def test_changing_the_filters_later_never_drops_or_swaps_the_ranking(image, origin, endpoint):
    client = TestClient(app)
    body = _upload(image, HEADER + _track(origin)).json()
    r = client.post(endpoint, params={"investigation_id": body["id"]}, json={"spatial_proximity": 50})
    assert r.status_code == 409 and "no longer available" in r.json()["detail"]
    assert [c.vessel_name for c in orch._STORE[body["id"]].candidates] == ["MV YOUR SHIP"]


@pytest.mark.parametrize("async_job", [False, True])
def test_the_ship_file_is_deleted_after_the_check(image, origin, tmp_path, monkeypatch, async_job):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    body = _upload(image, HEADER + _track(origin), status=202 if async_job else 200, async_job=async_job).json()
    deadline = time.time() + 60
    while async_job and body.get("status") not in ("completed", "failed") and time.time() < deadline:
        time.sleep(0.3)
        body = TestClient(app).get(f"/api/jobs/{body.get('id') or body.get('job_id')}").json()
    if async_job:
        assert body["status"] == "completed", body
    assert [p for p in os.listdir(tmp_path) if p.endswith((".csv", ".tif"))] == []


def test_the_same_key_with_another_ship_file_is_not_the_same_request(image, origin):
    def send(ships):
        return TestClient(app).post(
            "/api/satellite/upload", headers={"Idempotency-Key": "ships-key-0001"}, params={"channel_order": "VH,VV", "observed_time": TAKEN},
            files={"file": ("scene.tif", image, "image/tiff"), "ais_file": ("s.csv", ships, "text/csv")})
    assert send(HEADER + _track(origin)).status_code == 200
    assert send(HEADER + _track(origin, "MV ANOTHER")).status_code in (409, 422)


def test_too_many_positions_are_refused_with_a_reason(image, origin, monkeypatch):
    monkeypatch.setattr(ais_adapters, "MAX_SHIP_POSITIONS", 5)
    r = _upload(image, HEADER + _track(origin))
    _assert_not_run(r.json(), r.text, "too many positions")


def test_a_ship_inside_a_wide_position_range_is_read_from_the_file(tmp_path):
    when = datetime(2019, 1, 1, 5, 0)
    path = tmp_path / "wide.csv"
    path.write_text(HEADER + f"419000111,2019-01-01T05:00:00,{19.0 + 55 / 111.195:.5f},71.0,10,90,90,MV WIDE,Tanker,1\n", encoding="utf-8")
    assert len(ais_adapters.read_ship_file(path, SlickPath.point(19.0, 71.0, when, 57.8), 50.0, 2.0).records) == 1
    assert not ais_adapters.read_ship_file(path, SlickPath.point(19.0, 71.0, when, 5.0), 50.0, 2.0).records


def test_too_many_scanned_rows_are_refused_with_a_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(ais_adapters, "MAX_CSV_ROWS_SCANNED", 5)
    when = datetime(2019, 1, 1, 5, 0)
    # 8 valid but far-away rows
    far_csv = tmp_path / "far.csv"
    far_csv.write_text(
        HEADER + "".join(
            f"419000111,2019-01-01T05:0{i}:00,50.0,10.0,10,90,90,MV FAR,Tanker,1\n"
            for i in range(8)
        ),
        encoding="utf-8",
    )
    far_res = ais_adapters.read_ship_file(far_csv, SlickPath.point(19.0, 71.0, when), 50.0, 2.0)
    assert far_res.records == []
    assert far_res.not_covered and "more than 5 rows to scan" in far_res.not_covered

    # 8 malformed/skipped rows must also hit the scan cap
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text(HEADER + "bad,not-a-date,xx,yy,1,2,3,MV BAD,Tanker,1\n" * 8, encoding="utf-8")
    bad_res = ais_adapters.read_ship_file(bad_csv, SlickPath.point(19.0, 71.0, when), 50.0, 2.0)
    assert bad_res.records == []
    assert bad_res.not_covered and "more than 5 rows to scan" in bad_res.not_covered

    # Pre-flight upload validation must enforce the same scan cap
    with pytest.raises(ValueError, match="more than 5 rows to scan"):
        ais_adapters.check_ship_file(bad_csv)


def test_combined_upload_size_limit_enforced_server_side(monkeypatch):
    from dataclasses import replace
    import app.main as main_mod
    from app.config import get_settings

    # Image is 60% of the cap, CSV is 60% of the cap -> each fits alone, combined (120%) must 413.
    real_settings = get_settings()
    small_settings = replace(real_settings, max_upload_size_mb=0.05)  # 52,428 bytes
    monkeypatch.setattr(main_mod, "get_settings", lambda: small_settings)
    part_bytes = 32_000
    assert part_bytes < small_settings.max_upload_size_bytes
    assert part_bytes * 2 > small_settings.max_upload_size_bytes
    csv_payload = HEADER.encode("utf-8") + b"a" * (part_bytes - len(HEADER))
    r = TestClient(app).post(
        "/api/satellite/upload",
        files={
            "file": ("scene.png", b"\x89PNG" + b"0" * (part_bytes - 4), "image/png"),
            "ais_file": ("ships.csv", csv_payload, "text/csv"),
        },
        params={"observed_time": TAKEN},
    )
    assert r.status_code == 413, r.text[:300]
    assert "combined" in r.json()["detail"].lower()


def test_reader_handles_excel_exports_offsets_and_dates_without_a_time(tmp_path):
    path = tmp_path / "s.csv"
    path.write_bytes("\ufeffMMSI,BaseDateTime,LAT,LON,VesselName\n1,2019-01-01T10:42:00+05:30,19,71,A\n2,2019-01-01,19,71,B\n".encode()
                     + b"3,2019-01-01 05:12:00,19,71,Caf\xe9\n")
    assert [(r.mmsi, r.timestamp) for r in GenericCSVAISAdapter().read(path)] == [
        ("1", datetime(2019, 1, 1, 5, 12)), ("3", datetime(2019, 1, 1, 5, 12))]


NOAA_2025 = "mmsi,base_date_time,longitude,latitude,sog,cog,heading,vessel_name,imo,call_sign,vessel_type,status\n"


def test_reader_accepts_the_column_names_noaa_uses_since_2025(tmp_path):
    f = tmp_path / "noaa.csv"
    f.write_text(NOAA_2025 + "366000001,2025-06-01 00:00:05,-90.5,28.25,10.1,88.0,90,MV NEW FORMAT,IMO9876543,WDA1234,80,0\n")
    [r] = GenericCSVAISAdapter().read(f)
    assert (r.mmsi, r.timestamp, r.lat, r.lon) == ("366000001", datetime(2025, 6, 1, 0, 0, 5), 28.25, -90.5)
    assert (r.sog, r.cog, r.heading) == (10.1, 88.0, 90.0)
    assert (r.vessel_name, r.imo, r.call_sign, r.vessel_type) == ("MV NEW FORMAT", "IMO9876543", "WDA1234", "80")


def test_reader_treats_the_ais_not_available_codes_as_missing(tmp_path):
    f = tmp_path / "codes.csv"
    f.write_text(HEADER + "1,2025-06-01T00:00:00,19,71,102.3,360.0,511,A,80,1\n" + "1,2025-06-01T00:05:00,19,71,0.0,0.0,0,A,80,1\n"
                 + "1,2025-06-01T00:10:00,19,71,-0.1,-23.4,-1,A,80,1\n" + "1,2025-06-01T00:15:00,19,71,102.2,359.9,359,A,80,1\n")
    assert [(r.sog, r.cog, r.heading) for r in GenericCSVAISAdapter().read(f)] == [
        (None, None, None), (0.0, 0.0, 0.0), (None, None, None), (102.2, 359.9, 359.0)]


def test_a_missing_speed_code_never_raises_a_score_or_adds_a_flag(tmp_path):
    start = datetime(2025, 6, 1)

    def result(speeds):
        f = tmp_path / "ship.csv"
        f.write_text(HEADER + "".join(f"1,{start + timedelta(minutes=5 * i):%Y-%m-%dT%H:%M:%S},19.01,{70.0 + 0.0176 * i:.5f},{s},90,90,A,80,1\n"
                                      for i, s in enumerate(speeds)))
        slick = SlickPath.point(19.0, 71.0, start + timedelta(hours=6), 5.0)
        [c] = rank_candidates(match_ships(GenericCSVAISAdapter().read(f), slick, 50, 12).trajectories, detection_time=slick.end)
        return c.final_score, [x.description for x in c.behavior_flags]

    speeds = [12.0] * 72
    score, flags = result(speeds)
    speeds[60] = 102.3
    score_with_code, flags_with_code = result(speeds)
    assert score_with_code <= score and flags_with_code == flags
