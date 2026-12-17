"""Offline tests for artist recovery: the gated enrichment service + API.

No network: the metadata fetch is injected, so these tests assert the real
contract — which tracks a pass considers, that a recovered artist is persisted
(and survives a restart), that failed attempts are not retried immediately, and
that the whole feature is behind its setting.
"""
import pytest
from fastapi.testclient import TestClient

from fyp2mp3 import db as DB, registry as R
from fyp2mp3.api.app import create_app
from fyp2mp3.services import enrich

from steps import case


@pytest.fixture()
def api(tmp_path):
    """Isolated app + client with a temp DB."""
    cfg = {"db_path": str(tmp_path / "api.db"), "output_dir": str(tmp_path),
           "ux": False}
    DB.ensure_db(cfg)
    app = create_app(cfg)
    return TestClient(app), cfg


def _seed(cfg, vid, title, artist=None, source="radio"):
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, vid, title=title, artist=artist, source=source)


# --------------------------------------------------------------------------- #
# service
# --------------------------------------------------------------------------- #
@case("enrich.candidates.only-empty-artists",
      "a recovery pass only considers tracks whose artist is empty",
      "enrich", "positive")
def test_candidates_selection(api):
    _client, cfg = api
    _seed(cfg, "artistAAAAA", "Has Artist", artist="Real Artist")
    _seed(cfg, "missingAAAA", "No Artist")
    _seed(cfg, "missingBBBB", "Also Missing")
    ids = enrich.candidates(cfg)
    assert set(ids) == {"missingAAAA", "missingBBBB"}
    # an explicit id list narrows the pass to the nodes the frontend shows
    assert enrich.candidates(cfg, track_ids=["missingBBBB"]) == ["missingBBBB"]
    assert enrich.candidates(cfg, track_ids=["artistAAAAA"]) == []
    assert enrich.candidates(cfg, limit=1) in (["missingAAAA"], ["missingBBBB"])


@case("enrich.run.persists-and-is-gated",
      "the injected (gated) fetch result is persisted as the artist and the "
      "pass reports what it changed",
      "enrich", "positive")
def test_enrich_persists_artist(api):
    _client, cfg = api
    _seed(cfg, "missingAAAA", "2am")
    _seed(cfg, "missingBBBB", "Personal")
    calls = []

    def fake_fetch(vid, cfg2):
        calls.append(vid)
        if vid == "missingAAAA":
            return {"title": "2am",
                    "description": "Provided to YouTube by Label\n\n"
                                   "2am · ohladays"}
        return {"title": "Personal", "channel": "Random Reposts"}  # nothing

    res = enrich.enrich_artists(cfg, fetch=fake_fetch)
    assert res["checked"] == 2 and res["updated"] == 1
    assert res["artists"] == {"missingAAAA": "ohladays"}
    assert sorted(calls) == ["missingAAAA", "missingBBBB"]
    # persisted -> visible on the read API and on a fresh app (restart)
    assert enrich.artists_for(cfg, ["missingAAAA"]) == {"missingAAAA": "ohladays"}
    client2 = TestClient(create_app(cfg))
    assert client2.get("/api/tracks/artists?ids=missingAAAA").json()["artists"] \
        == {"missingAAAA": "ohladays"}


@case("enrich.run.no-immediate-retry",
      "a track that yielded nothing is not looked up again right away",
      "enrich", "positive")
def test_no_immediate_retry(api):
    _client, cfg = api
    _seed(cfg, "missingAAAA", "2am")
    calls = []

    def fake_fetch(vid, cfg2):
        calls.append(vid)
        return {"title": "2am"}          # nothing recoverable

    enrich.enrich_artists(cfg, fetch=fake_fetch)
    assert calls == ["missingAAAA"]
    # second pass: the failure is remembered, so no request goes out
    assert enrich.enrich_artists(cfg, fetch=fake_fetch)["checked"] == 0
    assert calls == ["missingAAAA"]


@case("enrich.run.respects-setting",
      "artist recovery can be switched off entirely",
      "enrich", "negative")
def test_enrich_disabled(api):
    _client, cfg = api
    _seed(cfg, "missingAAAA", "2am")
    cfg["artist_enrichment_enabled"] = False
    called = []
    out = enrich.enrich_artists(cfg, fetch=lambda v, c: called.append(v))
    assert out.get("disabled") is True and called == []


@case("enrich.run.serialized",
      "two concurrent passes cannot duplicate the (gated) work",
      "enrich", "positive")
def test_enrich_serialized(api):
    _client, cfg = api
    _seed(cfg, "missingAAAA", "2am")
    enrich._run_lock.acquire()
    try:
        out = enrich.enrich_artists(cfg, fetch=lambda v, c: None)
        assert out.get("busy") is True
    finally:
        enrich._run_lock.release()


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #
@case("enrich.api.read-and-trigger",
      "GET /api/tracks/artists is read-only and POST queues a bounded pass",
      "enrich", "positive")
def test_api_endpoints(api):
    client, cfg = api
    _seed(cfg, "missingAAAA", "2am")
    _seed(cfg, "artistAAAAA", "Has Artist", artist="Real Artist")

    body = client.get("/api/tracks/artists?ids=artistAAAAA,missingAAAA").json()
    assert body["artists"] == {"artistAAAAA": "Real Artist"}
    assert body["missing_total"] == 1
    # the route must not be shadowed by /api/tracks/{video_id}
    assert client.get("/api/tracks/artists").status_code == 200

    # BackgroundTasks run after the response, so the queued pass itself is not
    # asserted here (it would hit YouTube); the planning/queueing contract is
    # covered by _queue_artist_recovery below.
    assert enrich.candidates(cfg, limit=5) == ["missingAAAA"]


@case("enrich.api.post-runs-in-background",
      "POST /api/tracks/artists/enrich queues a pass that persists what the "
      "(stubbed, gated) fetch returns — without blocking the response",
      "enrich", "positive")
def test_api_post_enrich(api, monkeypatch):
    client, cfg = api
    _seed(cfg, "missingAAAA", "2am")

    def fake_fetch(vid, cfg2=None):
        return {"title": "2am", "channel": "ohladaysVEVO"}

    monkeypatch.setattr("fyp2mp3.finder.fetch_video_metadata", fake_fetch)
    res = client.post("/api/tracks/artists/enrich",
                      json={"ids": ["missingAAAA"], "limit": 3})
    body = res.json()
    assert res.status_code == 200 and body["ok"] is True
    assert body["queued"] == 1 and body["ids"] == ["missingAAAA"]
    # TestClient runs the background task before returning, so the artist is
    # already persisted and the read endpoint reports it.
    assert client.get("/api/tracks/artists?ids=missingAAAA").json()["artists"] \
        == {"missingAAAA": "ohladays"}
    assert client.get("/api/tracks/artists").json()["missing_total"] == 0


@case("enrich.api.graph-trigger-helper",
      "a freshly pulled graph with artist-less nodes queues recovery; an "
      "already-tagged graph queues nothing",
      "enrich", "positive")
def test_api_graph_trigger(api):
    from fyp2mp3.api import app as app_mod
    _client, cfg = api

    tasks = []

    class FakeBG:
        def add_task(self, fn, *a, **kw):
            tasks.append((fn, a, kw))

    payload = {"nodes": [
        {"id": "missingAAAA", "data": {"trackId": "missingAAAA", "artist": ""}},
        {"id": "artistAAAAA", "data": {"trackId": "artistAAAAA",
                                       "artist": "Real Artist"}},
    ]}
    app_mod._queue_artist_recovery(FakeBG(), cfg, payload)
    assert len(tasks) == 1
    fn, args, kwargs = tasks[0]
    assert fn is enrich.enrich_artists
    assert kwargs["track_ids"] == ["missingAAAA"]

    tasks.clear()
    app_mod._queue_artist_recovery(
        FakeBG(), cfg,
        {"nodes": [{"id": "x", "data": {"trackId": "x", "artist": "A"}}]})
    assert tasks == []

    cfg["artist_enrichment_enabled"] = False
    app_mod._queue_artist_recovery(
        FakeBG(), cfg,
        {"nodes": [{"id": "y", "data": {"trackId": "y", "artist": ""}}]})
    assert tasks == []
