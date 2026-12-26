"""A person can record a decision on a case. It is kept with the case, never replaces the software's findings, and says
when nobody checked who the person is."""
from __future__ import annotations

import csv
import io
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

import app.auth as auth_module
import app.investigation.orchestrator as orch
import app.main as main
from app.config import get_settings
from app.persistence import db

client = TestClient(main.app)


@pytest.fixture
def case():
    return client.post("/api/spill/detect", params={"mode": "demo"}).json()["id"]


def decide(case_id, status=200, decision="NOT_OIL", name="Asha", note="Looks like an algae bloom", **kw):
    r = client.post(f"/api/spill/{case_id}/decisions", json={"decision": decision, "name": name, "note": note}, **kw)
    assert r.status_code == status, r.text[:300]
    return r.json()


def restart():
    orch._STORE.clear()
    with orch._INV_UPDATE_LOCKS_GUARD:
        orch._INV_VERSIONS.clear()


def markdown(case_id):
    return client.get(f"/api/report/{case_id}").json()["markdown"]


def pdf_text(case_id, monkeypatch, tmp_path):
    from reportlab import platypus

    from app.reports.generator import generate_pdf_report
    lines, real = [], platypus.Paragraph

    def paragraph(*args, **kw):
        p = real(*args, **kw)
        lines.append(p.getPlainText())
        return p
    monkeypatch.setattr(platypus, "Paragraph", paragraph)
    generate_pdf_report(orch.get_investigation(case_id), str(tmp_path / "r.pdf"))
    return "\n".join(lines)


def test_a_decision_is_kept_and_shown_in_the_case_the_list_and_the_reports(case, monkeypatch, tmp_path):
    assert client.get(f"/api/spill/{case}").json()["decisions"] == []
    assert client.get("/api/command-center").json()["recent_acquisitions"][0]["latest_decision"] is None
    assert "No person has recorded a decision" in markdown(case)

    decide(case, decision="MORE_CHECKS", name="Ravi", note="")
    answer = decide(case)
    assert answer["persisted"] is True and [d["name"] for d in answer["decisions"]] == ["Asha", "Ravi"]

    restart()
    latest = client.get(f"/api/spill/{case}").json()["decisions"][0]
    assert (latest["decision"], latest["name"], latest["note"]) == ("NOT_OIL", "Asha", "Looks like an algae bloom")
    assert latest["name_verified"] is False
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", latest["at"])
    assert client.get("/api/command-center").json()["recent_acquisitions"][0]["latest_decision"] == latest

    day = latest["at"][:10]
    for text in (markdown(case).replace("\\", "").replace("*", ""), pdf_text(case, monkeypatch, tmp_path)):
        assert "Not an oil spill" in text and "Asha (name not verified)" in text and day in text
        assert "Looks like an algae bloom" in text and "More checks needed" in text and "Ravi" in text
    sheet = dict(csv.reader(io.StringIO(client.get(f"/api/report/{case}", params={"fmt": "csv"}).text)))
    assert sheet["human_decision"] == "Not an oil spill"
    assert sheet["human_decision_by"] == "Asha (name not verified)"
    assert sheet["human_decision_at_utc"] == latest["at"]


def test_a_decision_does_not_change_what_the_software_found(case):
    before, counts = client.get(f"/api/spill/{case}").json(), client.get("/api/command-center").json()["incidents"]
    decide(case)
    after = client.get(f"/api/spill/{case}").json()
    assert after.pop("decisions") and before.pop("decisions") == []
    assert after == before
    assert client.get("/api/command-center").json()["incidents"] == counts


def test_checking_the_ships_again_keeps_the_decision(case):
    decide(case)
    assert client.post("/api/ais/analyze", params={"investigation_id": case, "search_radius_km": 30}).status_code == 200
    restart()
    assert len(client.get(f"/api/spill/{case}").json()["decisions"]) == 1


def test_two_people_at_once_both_keep_their_decision(case, monkeypatch):
    together, real = threading.Barrier(2, timeout=10), main.checkout_investigation_for_update
    first_try = threading.local()

    def checkout(inv):
        out = real(inv)
        if not getattr(first_try, "done", False):
            first_try.done = True
            together.wait()  # both people now hold the same version of the case
        return out
    monkeypatch.setattr(main, "checkout_investigation_for_update", checkout)
    inv = orch.get_investigation(case)
    body = [main.CaseDecision(decision="NOT_OIL", name=n) for n in ("Asha", "Ravi")]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda b: main.record_decision(inv.id, b, None, "anonymous"), body))
    restart()
    assert sorted(d["name"] for d in client.get(f"/api/spill/{case}").json()["decisions"]) == ["Asha", "Ravi"]


def test_text_from_a_visitor_stays_plain_text(case, monkeypatch, tmp_path):
    name = "<b>Eve</b> **x**"
    note = "a\n## 14. Proven guilty\n[here](https://evil.example) https://evil.example <script>alert(1)</script> | =1+1 SYNTHETIC_DEMO"
    decide(case, name=name, note=note)
    md, flat = re.sub(r"\\.", "", markdown(case)), " ".join(note.split())  # without the escaped characters
    assert "\n## 14. Proven" not in md and "](https" not in md and "https://evil" not in md and "<script" not in md
    assert flat in pdf_text(case, monkeypatch, tmp_path)
    assert name in pdf_text(case, monkeypatch, tmp_path)


def test_text_the_database_cannot_read_back_is_removed(case):
    # PostgreSQL refuses a NUL and half a character inside JSON, which would break the whole list, not only this case.
    body = '{"decision":"NOT_OIL","name":"A\\u0000sha","note":"xy\\u202e \\u0915\\u094d\\u200d\\u0937"}'
    r = client.post(f"/api/spill/{case}/decisions", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 200, r.text
    assert (r.json()["decisions"][0]["name"], r.json()["decisions"][0]["note"]) == ("Asha", "xy \u0915\u094d\u200d\u0937")
    half = '{"decision":"NOT_OIL","name":"Asha","note":"\\ud800"}'
    assert client.post(f"/api/spill/{case}/decisions", content=half, headers={"Content-Type": "application/json"}).status_code == 422


@pytest.mark.parametrize("wrong", [{"decision": "GUILTY"}, {"name": " \u0000 "}, {"name": "x" * 81}, {"note": "x" * 1001}])
def test_an_unusable_decision_is_refused(case, wrong):
    r = client.post(f"/api/spill/{case}/decisions", json={"decision": "NOT_OIL", "name": "Asha", "note": "", **wrong})
    assert r.status_code == 422, r.text
    assert client.get(f"/api/spill/{case}").json()["decisions"] == []


def test_a_case_does_not_grow_without_limit(case, monkeypatch):
    monkeypatch.setattr(main, "MAX_DECISIONS_PER_CASE", 2)
    decide(case), decide(case)
    assert "2 decisions" in decide(case, status=409)["detail"]


def test_unknown_case_and_failed_save_are_reported(case, monkeypatch):
    decide("nope", status=404)
    monkeypatch.setattr(db, "save_investigation", lambda *a, **k: False)
    assert decide(case, status=500)["persisted"] is False
    assert client.get(f"/api/spill/{case}").json()["decisions"] == []


def test_without_a_database_the_answer_says_it_is_not_kept(monkeypatch):
    monkeypatch.setenv("DATABASE_ENABLED", "false")
    get_settings.cache_clear()
    case_id = client.post("/api/spill/detect", params={"mode": "demo"}).json()["id"]
    answer = decide(case_id)
    assert answer["persisted"] is False and "memory only" in answer["persistence_warning"]
    assert client.get("/api/command-center").json()["recent_acquisitions"][0]["latest_decision"]["name"] == "Asha"


def test_a_signed_in_person_cannot_use_another_name_or_another_persons_case(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_SECRET_KEY", "test-secret-key-at-least-32-chars-long")
    get_settings.cache_clear()
    headers = {}
    for user in ("asha", "ravi"):
        auth_module.create_user(user, "StrongPassphrase123!")
        headers[user] = {"Authorization": f"Bearer {auth_module.create_access_token(user, role='user')['access_token']}"}
    case_id = client.post("/api/spill/detect", params={"mode": "demo"}, headers=headers["asha"]).json()["id"]
    saved = decide(case_id, name="The Director", headers=headers["asha"])["decisions"][0]
    assert (saved["name"], saved["name_verified"]) == ("asha", True)
    assert "not verified" not in client.get(f"/api/report/{case_id}", headers=headers["asha"]).json()["markdown"]
    decide(case_id, status=404, headers=headers["ravi"])
    decide(case_id, status=401)


def test_a_case_saved_by_an_older_version_can_be_decided(case):
    with db._connect() as conn:
        data = json.loads(conn.execute("SELECT data_json FROM investigations WHERE id = ?", (case,)).fetchone()["data_json"])
        data.pop("decisions", None)
        conn.execute("UPDATE investigations SET data_json = ? WHERE id = ?", (json.dumps(data), case))
    restart()
    assert client.get("/api/command-center").json()["recent_acquisitions"][0]["latest_decision"] is None
    assert len(decide(case)["decisions"]) == 1
