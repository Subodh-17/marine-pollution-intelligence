"""Failures the server survives must still be visible in its log."""
from __future__ import annotations

import urllib.request

from app.ml import detector
from app.persistence import db, jobs, pg_backup


def _capture(monkeypatch, module):
    seen = []
    monkeypatch.setattr(module._log, "warning", lambda msg, *a, **k: seen.append((msg, k.get("extra") or {})))
    return seen


def test_a_reservation_that_could_not_be_deleted_is_logged(monkeypatch):
    def broken(*_a, **_k):
        raise OSError("disk")

    monkeypatch.setattr(db, "_connect", broken)
    in_jobs, in_db = _capture(monkeypatch, jobs), []
    monkeypatch.setattr(db._log, "warning", lambda msg, *a, **k: in_db.append((msg, k.get("extra") or {})))
    jobs.release_unstarted_operation("op-1")  # still does not raise: the caller answers the user
    assert in_jobs == [("unstarted_job_not_deleted", {"job_id": "op-1", "error": "OSError"})]
    assert in_db == [("operation_not_deleted", {"job_id": "op-1", "error": "OSError"})]


def test_a_backup_warning_that_was_not_delivered_says_so_without_the_address(monkeypatch, capsys):
    def broken(*_a, **_k):
        raise OSError("no route")

    monkeypatch.setattr(urllib.request, "urlopen", broken)
    pg_backup._notify_webhook("https://hooks.example.test/secret-path", {"status": "failed"})
    err = capsys.readouterr().err
    assert "was not delivered (OSError)" in err and "secret-path" not in err


def test_an_unreadable_training_history_is_logged(monkeypatch, tmp_path):
    (tmp_path / "classifier_training_history.json").write_text("{broken", encoding="utf-8")
    seen = _capture(monkeypatch, detector)
    engine = object.__new__(detector.MLDetectorEngine)
    engine.training_history, engine.classifier_loaded, engine.segmenter_loaded = None, False, False
    try:
        engine._finish_load(str(tmp_path))
    except AttributeError:
        pass  # the rest of the loader needs a real engine; the history is read first
    assert [m for m, _ in seen] == ["training_history_unreadable"]
