"""API surface tests for the priority scheduler: /api/scheduler + 503 mapping.

Offline (temp DB, no network). Verifies the observability endpoint the queue
panel consumes and that a scheduler timeout maps to HTTP 503 (busy, retry)
instead of an opaque 500.
"""
import threading

import pytest
from fastapi.testclient import TestClient

from fyp2mp3 import scheduler as S
from fyp2mp3.api.app import create_app
from fyp2mp3 import db as DB

from steps import case


@pytest.fixture()
def api(tmp_path):
    cfg = {"db_path": str(tmp_path / "sched-api.db"),
           "output_dir": str(tmp_path / "music")}
    DB.ensure_db(cfg)
    return TestClient(create_app(cfg))


@pytest.fixture(autouse=True)
def _clean_gate():
    S.reset_for_tests()
    yield
    S.reset_for_tests()


# --------------------------------------------------------------------------- #
# GET /api/scheduler
# --------------------------------------------------------------------------- #
@case("api.scheduler.status-shape",
      "GET /api/scheduler returns active/waiting/counters + the tier legend",
      "api", "scheduler", "positive")
def test_scheduler_status_shape(api):
    r = api.get("/api/scheduler")
    assert r.status_code == 200
    body = r.json()
    for key in ("active", "waiting", "waiting_count", "granted",
                "total_waited_seconds", "max_waited_seconds", "legend",
                "max_wait_seconds"):
        assert key in body
    assert body["active"] is None
    assert body["waiting_count"] == 0
    # the legend documents every configured tier (frontend consumption)
    assert body["legend"]["1"]["name"] == "interactive"
    assert body["legend"]["2"]["name"] == "single-download"
    assert body["legend"]["3"]["name"] == "download-queue"
    assert body["legend"]["4"]["name"] == "background-fetch"
    # config knob is surfaced for the frontend
    assert body["max_wait_seconds"] >= 0


@case("api.scheduler.status-shows-active",
      "the gate's active task shows up in /api/scheduler while a slot is held",
      "api", "scheduler", "positive")
def test_scheduler_status_shows_active(api):
    release = threading.Event()
    entered = threading.Event()

    def hold():
        with S.slot(S.Priority.DOWNLOAD_QUEUE, "queue download trackAAAAA1"):
            entered.set()
            release.wait(5)

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    assert entered.wait(5)

    r = api.get("/api/scheduler")
    body = r.json()
    assert body["active"]["label"] == "queue download trackAAAAA1"
    assert body["active"]["priority_name"] == "download-queue"

    release.set()
    t.join(5)


# --------------------------------------------------------------------------- #
# SchedulerTimeout -> 503
# --------------------------------------------------------------------------- #
@case("api.scheduler.timeout-maps-503",
      "a scheduler wait timeout surfaces as HTTP 503 (busy, retry), not 500",
      "api", "scheduler", "negative")
def test_scheduler_timeout_maps_to_503(api, monkeypatch):
    # Force the discovery fetch (which holds a scheduler slot) to blow the
    # wait budget the moment it queues.
    import fyp2mp3.services.discovery as D

    def slow_fetch(vid, cfg):
        # Simulate: the gate is busy (a long download holds the slot) and the
        # caller's wait budget is exhausted.
        raise S.SchedulerTimeout(
            "scheduler wait timed out for 'lookup x' (priority interactive): "
            "behind active task 'download y' (download-queue)")

    monkeypatch.setattr(D, "fetch_track", slow_fetch)
    r = api.post("/api/resolve-track", json={"video_id": "aaaaaaaaaaa"})
    assert r.status_code == 503, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["error"] == "scheduler busy"
    assert "behind active task" in body["detail"]
