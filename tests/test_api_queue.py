"""Offline REST-API tests for the download queue surface (Pass 2).

Exercises the FastAPI routes (:meth:`~/downloads/queue`, pause/resume/cancel,
DELETE) against a temp DB. Downloading itself is faked via the queue service's
worker (see test_queue.py); these tests verify the HTTP contract, the
auto-clear + skip rules through the API, error mapping, and the GET payload's
shape.
"""
import pytest
from fastapi.testclient import TestClient

from fyp2mp3 import db as DB
from fyp2mp3 import registry as R
from fyp2mp3.api.app import create_app
from fyp2mp3.downloader import DownloadResult
from fyp2mp3.services import queue as Q

from steps import case


@pytest.fixture()
def env(tmp_path):
    """Temp DB with one downloaded track and one fresh (downloadable) track."""
    cfg = {"db_path": str(tmp_path / "api.db"),
           "output_dir": str(tmp_path / "music"),
           "embed_metadata": True}
    (tmp_path / "music").mkdir(exist_ok=True)
    DB.ensure_db(cfg)
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, "trackAAAAA1", state="downloaded",
                       title="Owned", artist="Alpha",
                       url="https://www.youtube.com/watch?v=trackAAAAA1")
        R.upsert_track(conn, "trackBBBBB2", state="previously_seen",
                       title="Fresh", artist="Beta",
                       url="https://www.youtube.com/watch?v=trackBBBBB2")
    return cfg


@pytest.fixture()
def api(env):
    return TestClient(create_app(env))


class FakeDL:
    def __call__(self, cfg, url, meta):
        vid = meta.get("id")
        return DownloadResult(url=url, okay=True, files=[f"/out/{vid}.mp3"],
                              info={"id": vid, "title": meta.get("title")})


# --------------------------------------------------------------------------- #
# POST /api/downloads/queue
# --------------------------------------------------------------------------- #
@case("api.queue.enqueue.skips-downloaded",
      "enqueue adds fresh tracks and ignores already-downloaded ones",
      "api", "queue", "positive")
def test_api_enqueue_skips_downloaded(api):
    r = api.post("/api/downloads/queue",
                 json={"track_ids": ["trackAAAAA1", "trackBBBBB2"]})
    assert r.status_code == 200
    body = r.json()
    assert body["added"] == 1
    assert body["skipped_downloaded"] == 1


@case("api.queue.enqueue.empty-rejected",
      "an empty track_ids list is invalid (no silent no-op)",
      "api", "queue", "negative")
def test_api_enqueue_empty_rejected(api):
    r = api.post("/api/downloads/queue", json={"track_ids": []})
    assert r.status_code == 422
    r2 = api.post("/api/downloads/queue", json={"track_ids": "not-a-list"})
    assert r2.status_code == 422


@case("api.queue.enqueue.autoclear",
      "a fresh batch through the API auto-clears the idle queue's finals",
      "api", "queue", "positive")
def test_api_enqueue_auto_clears_idle_batch(env, api):
    Q.set_output_dir(env, env["output_dir"])
    api.post("/api/downloads/queue", json={"track_ids": ["trackBBBBB2"]})
    # complete the item via the (fake) queue worker
    Q.QueueWorker(env, download_fn=FakeDL(), poll_interval=0.01)._tick()
    assert Q.queue_status(env)["counts"]["completed"] == 1

    r = api.post("/api/downloads/queue",
                 json={"track_ids": ["trackCCCCC3", "trackDDDDDD4"]})
    assert r.status_code == 200
    assert r.json()["cleared"] == 1   # previous completed row cleared
    data = Q.queue_status(env)
    assert data["counts"]["completed"] == 0
    assert data["counts"]["pending"] == 2


# --------------------------------------------------------------------------- #
# GET /api/downloads/queue
# --------------------------------------------------------------------------- #
@case("api.queue.status.shape",
      "GET returns counts, worker state and full item rows",
      "api", "queue", "positive")
def test_api_queue_status_shape(api):
    api.post("/api/downloads/queue", json={"track_ids": ["trackBBBBB2"]})
    r = api.get("/api/downloads/queue")
    assert r.status_code == 200
    data = r.json()
    for key in ("items", "counts", "downloaded", "not_downloaded",
                "total", "worker"):
        assert key in data
    item = data["items"][0]
    assert item["track_id"] == "trackBBBBB2"
    assert item["title"] == "Fresh" and item["artist"] == "Beta"
    assert data["counts"]["pending"] == 1
    assert data["not_downloaded"] == 1 and data["downloaded"] == 0
    assert data["worker"]["running"] is False   # no worker in this process


# --------------------------------------------------------------------------- #
# pause / resume / cancel
# --------------------------------------------------------------------------- #
@case("api.queue.pause-resume", "pause + resume flip the persisted worker flag",
      "api", "queue", "positive")
def test_api_pause_resume(api):
    r = api.post("/api/downloads/pause")
    assert r.status_code == 200 and r.json()["paused"] is True
    r = api.post("/api/downloads/resume")
    assert r.status_code == 200 and r.json()["paused"] is False


@case("api.queue.cancel", "cancel flips all pending rows to cancelled",
      "api", "queue", "positive")
def test_api_cancel_all(api):
    api.post("/api/downloads/queue", json={"track_ids": ["trackBBBBB2"]})
    api.post("/api/downloads/queue", json={"track_ids": ["trackCCCCC3"]})
    r = api.post("/api/downloads/cancel")
    assert r.status_code == 200
    assert r.json()["cancelled"] == 2
    data = api.get("/api/downloads/queue").json()
    assert data["counts"]["cancelled"] == 2


@case("api.queue.retry", "POST /api/downloads/retry re-queues failed rows",
      "api", "queue", "positive")
def test_api_retry_failed(env, api):
    api.post("/api/downloads/queue", json={"track_ids": ["trackBBBBB2"]})
    row = Q.claim_next(env)                          # claim -> downloading
    Q._finalize(env, row["id"], "failed", "bot wall")
    assert Q.queue_status(env)["counts"]["failed"] == 1
    r = api.post("/api/downloads/retry")
    assert r.status_code == 200
    assert r.json()["retried"] == 1
    data = api.get("/api/downloads/queue").json()
    assert data["counts"]["failed"] == 0
    assert data["counts"]["pending"] == 1


# --------------------------------------------------------------------------- #
# DELETE /api/downloads/queue/{track_id}
# --------------------------------------------------------------------------- #
@case("api.queue.remove", "DELETE removes one queue row",
      "api", "queue", "positive")
def test_api_remove_row(api):
    api.post("/api/downloads/queue", json={"track_ids": ["trackBBBBB2"]})
    r = api.delete("/api/downloads/queue/trackBBBBB2")
    assert r.status_code == 200
    assert r.json()["removed"] is True
    data = api.get("/api/downloads/queue").json()
    assert data["total"] == 0


@case("api.queue.remove.missing-404",
      "DELETE for a track not in the queue maps to 404",
      "api", "queue", "negative")
def test_api_remove_missing_404(api):
    r = api.delete("/api/downloads/queue/trackZZZZZZ9")
    assert r.status_code == 404
    assert r.json()["error"]