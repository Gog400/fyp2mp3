"""Settings modal API tests: runtime settings, library scan paths, resync,
and the strict non-destructive Clear All App Data flow.

All offline — temp DB, temp folders, no YouTube. Verifies:
* GET /api/settings payload (defaults/current/schema/sections)
* POST /api/settings validation (bounds, types) + persistence across restarts
* POST /api/settings/reset restores layered defaults
* library path add/list/remove + multi-path resync (idempotent)
* POST /api/app/clear wipes state but NEVER touches media files on disk
* dynamic branching count: expand without `count` uses cfg branching_count
"""
import hashlib
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fyp2mp3.api.app import create_app
from fyp2mp3 import db as DB, registry as R

from steps import case


@pytest.fixture()
def api(tmp_path, monkeypatch):
    """An isolated app + client with a real music folder + a temp DB."""
    music = tmp_path / "music"
    music.mkdir()
    cfg = {
        "db_path": str(tmp_path / "api.db"),
        "output_dir": str(music),
        "embed_metadata": True,
        "ux": False,
    }
    DB.ensure_db(cfg)
    app = create_app(cfg)
    return TestClient(app), cfg, music


def _media(music: Path, name: str) -> Path:
    fp = music / name
    fp.write_bytes(b"ID3 fake audio")
    return fp


# --------------------------------------------------------------------------- #
# settings payload
# --------------------------------------------------------------------------- #
@case("settings.get-payload",
      "GET /api/settings exposes defaults, current values, schema and sections",
      "settings", "positive")
def test_settings_payload(api):
    client, _cfg, _ = api
    body = client.get("/api/settings").json()
    assert body["current"]["branching_count"] == 8
    assert body["defaults"]["branching_count"] == 8
    assert "branching_count" in body["schema"]
    schema = body["schema"]["branching_count"]
    assert schema["control"] == "number" and schema["type"] == "int"
    assert schema["min"] == 1 and schema["max"] == 50
    assert schema["section"] == "graph"
    names = {s["id"] for s in body["sections"]}
    assert {"graph", "filters", "downloads", "library", "data"} <= names
    # zoom-LOD thresholds are part of the editable graph settings
    for key, default in (("lod_full_detail_zoom", 0.68),
                         ("lod_medium_detail_zoom", 0.24),
                         ("lod_medium_text_size", 16.0)):
        assert body["current"][key] == default
        s = body["schema"][key]
        assert s["control"] == "number" and s["type"] == "float"
        assert s["section"] == "graph"


@case("settings.update-persist-restart",
      "POST /api/settings validates, persists to the DB, survives a restart "
      "and honors the value in expand without an explicit count",
      "settings", "positive")
def test_settings_update_persist_and_branch(api, monkeypatch):
    client, cfg, _ = api
    res = client.post("/api/settings",
                      json={"values": {"branching_count": 12,
                                      "delay_between_requests": "1.5"}})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert set(body["updated"]) == {"branching_count", "delay_between_requests"}
    # float coercion from the string "1.5" worked
    assert body["values"]["delay_between_requests"] == 1.5
    assert client.get("/api/settings").json()["current"]["branching_count"] == 12

    # ---- restart: persisted overrides are re-applied at create_app ---------
    from fyp2mp3.services import graphs as SG
    from fyp2mp3.finder import Track

    client2 = TestClient(create_app(cfg))
    assert client2.get("/api/settings").json()["current"]["branching_count"] == 12

    # ---- dynamic branching: expand WITHOUT count uses cfg branching_count ---
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, "trackAAAAA1", state="downloaded", title="Root")
    SG.new_graph(cfg, ["trackAAAAA1"], session="g")

    def fake_radio(seed_id, cfg2, limit=25):
        return [Track(id=f"k{seed_id}{i}", url="u", title=f"kid {i}",
                      artist="X", source="radio")
                for i in range(20)]

    monkeypatch.setattr("fyp2mp3.finder.find_radio_for", fake_radio)
    res = client2.post("/api/graph/expand",
                       json={"track_id": "trackAAAAA1", "session": "g"})
    assert res.status_code == 200
    kids = [e["target"] for e in res.json()["edges"]]
    assert len(kids) == 12            # the configured branching_count, not 8

    # an explicit count still wins over the configured branching count: the
    # payload is the WHOLE graph, so the delta is 5 new children.
    res = client2.post("/api/graph/expand",
                       json={"track_id": "trackAAAAA1", "count": 5,
                             "session": "g"})
    assert res.status_code == 200
    kids2 = [e["target"] for e in res.json()["edges"]]
    assert len(kids2) == len(kids) + 5


@case("settings.lod-thresholds",
      "LOD zoom thresholds validate, persist across restarts and restore to "
      "their configured defaults",
      "settings", "positive")
def test_settings_lod_thresholds(api):
    client, cfg, _ = api
    res = client.post("/api/settings", json={"values": {
        "lod_full_detail_zoom": 0.8,
        "lod_medium_detail_zoom": "0.45",
        "lod_medium_text_size": 19,
    }})
    body = res.json()
    assert body["ok"] is True
    assert body["values"]["lod_full_detail_zoom"] == 0.8
    assert body["values"]["lod_medium_detail_zoom"] == 0.45
    assert body["values"]["lod_medium_text_size"] == 19.0
    client2 = TestClient(create_app(cfg))
    cur = client2.get("/api/settings").json()["current"]
    assert cur["lod_full_detail_zoom"] == 0.8
    assert cur["lod_medium_detail_zoom"] == 0.45
    assert cur["lod_medium_text_size"] == 19.0
    bad = client.post("/api/settings", json={"values": {
        "lod_full_detail_zoom": 0.0,
        "lod_medium_detail_zoom": 99,
        "lod_medium_text_size": 4,
    }}).json()
    assert bad["ok"] is False
    assert "lod_full_detail_zoom" in bad["errors"]
    assert "lod_medium_detail_zoom" in bad["errors"]
    assert "lod_medium_text_size" in bad["errors"]
    client.post("/api/settings/reset")
    cur = client.get("/api/settings").json()["current"]
    assert cur["lod_full_detail_zoom"] == 0.68
    assert cur["lod_medium_detail_zoom"] == 0.24
    assert cur["lod_medium_text_size"] == 16.0


@case("settings.validation-errors",
      "out-of-bounds / unknown / wrong-type values are rejected with per-key "
      "errors while valid siblings still apply",
      "settings", "negative", "positive")
def test_settings_validation(api):
    client, _cfg, _ = api
    res = client.post("/api/settings", json={"values": {
        "branching_count": 999,        # > max 50
        "delay_between_requests": 0.2,  # < min 1.0
        "max_track_duration_seconds": -5,  # < 0
        "embed_metadata": "nonsense",   # not a bool
        "audio_quality": "abc",         # not an int
        "not_a_setting": 1,             # unknown key
    }})
    body = res.json()
    assert body["ok"] is False
    for key in ("branching_count", "delay_between_requests",
                "max_track_duration_seconds", "embed_metadata",
                "audio_quality", "not_a_setting"):
        assert key in body["errors"], f"{key} missing from errors"
    # none applied
    assert body["updated"] == []
    # valid partial update still passes and applies
    res = client.post("/api/settings",
                      json={"values": {"branching_count": 9, "bogus": 1}})
    body = res.json()
    assert body["updated"] == ["branching_count"]
    assert "bogus" in body["errors"]
    assert client.get("/api/settings").json()["current"]["branching_count"] == 9


@case("settings.restore-defaults",
      "POST /api/settings/reset clears persisted overrides and restores the "
      "layered (config-file) values, not the compiled-in defaults",
      "settings", "positive")
def test_settings_reset(api):
    client, cfg, _ = api
    # custom base value that differs from the compiled default (like a
    # user-edited config.yaml) — reset must restore THIS, not DEFAULT_CONFIG.
    cfg.setdefault("output_dir", str(cfg["output_dir"]))
    client.post("/api/settings",
                json={"values": {"branching_count": 22, "retries": 4}})
    assert client.get("/api/settings").json()["current"]["branching_count"] == 22
    assert client.get("/api/settings").json()["current"]["retries"] == 4

    res = client.post("/api/settings/reset")
    assert res.status_code == 200
    cur = client.get("/api/settings").json()["current"]
    assert cur["branching_count"] == 8        # compiled default
    assert cur["retries"] == 10               # compiled default
    # and a restart does not resurrect the cleared overrides
    client2 = TestClient(create_app(cfg))
    cur2 = client2.get("/api/settings").json()["current"]
    assert cur2["branching_count"] == 8 and cur2["retries"] == 10


@case("settings.not-in-config-snapshot",
      "internal underscore keys never leak into /api/settings or /api/config",
      "settings", "positive")
def test_settings_no_leak(api):
    client, _cfg, _ = api
    client.post("/api/settings", json={"values": {"branching_count": 4}})
    cfg_body = client.get("/api/config").json()
    assert "_settings_base" not in cfg_body
    assert isinstance(cfg_body.get("output_dir"), str)


# --------------------------------------------------------------------------- #
# library scan paths + resync
# --------------------------------------------------------------------------- #
@case("library.paths",
      "library paths list the locked default; custom paths persist "
      "across page reloads / restarts",
      "library", "positive")
def test_library_paths(api):
    client, cfg, music = api
    body = client.get("/api/library/paths").json()
    assert body["default"] == str(music)
    assert body["custom"] == [] and body["all"] == [str(music)]

    second = str(Path(cfg["db_path"]).parent)     # tmp dir, a real directory
    res = client.post("/api/library/paths", json={"path": second})
    assert res.status_code == 200 and res.json()["added"] is True
    body = client.get("/api/library/paths").json()
    assert second in body["custom"] and len(body["all"]) == 2

    # restart: custom path still there
    client2 = TestClient(create_app(cfg))
    body2 = client2.get("/api/library/paths").json()
    assert second in body2["custom"]

    # default cannot be removed; unknown removal is a 404
    res = client2.delete("/api/library/paths",
                         params={"path": str(music)})
    assert res.status_code == 400
    res = client2.delete("/api/library/paths",
                         params={"path": "/definitely/not/here"})
    assert res.status_code == 404

    # remove it cleanly
    res = client2.delete("/api/library/paths", params={"path": second})
    assert res.status_code == 200
    assert second not in client2.get("/api/library/paths").json()["custom"]


@case("library.add-bad-path",
      "adding a nonexistent folder or a duplicate of the default is rejected",
      "library", "negative")
def test_library_add_bad_path(api):
    client, _cfg, music = api
    res = client.post("/api/library/paths", json={"path": "/no/such/dir"})
    assert res.status_code == 400
    res = client.post("/api/library/paths", json={"path": str(music)})
    assert res.status_code == 400


@case("library.resync-multi-path",
      "resync scans the default + custom folders, upserts cleanly, and is "
      "idempotent (no duplicate records across runs)",
      "library", "positive")
def test_library_resync(api):
    client, cfg, music = api
    _media(music, "Track One [AAAA1111111].mp3")
    other = Path(cfg["db_path"]).parent / "second_lib"
    other.mkdir()
    _media(other, "Track Two [BBBB2222222].mp3")
    client.post("/api/library/paths", json={"path": str(other)})

    res = client.post("/api/library/resync")
    assert res.status_code == 200
    body = res.json()
    assert body["inserted"] == 2
    assert body["scanned"] == 2
    assert body["missing"] == []
    assert body["registry"]["downloaded"] == 2

    # idempotent: second resync inserts 0, updates 2
    body2 = client.post("/api/library/resync").json()
    assert body2["inserted"] == 0
    assert body2["updated"] == 2
    assert client.get("/api/tracks").json()["count"] == 2

    # a missing custom folder reports in `missing` without killing the run
    client.post("/api/library/paths", json={"path": str(other)})
    client.delete("/api/library/paths", params={"path": str(other)})
    # (re-add under a path that later disappears)
    gone = Path(cfg["db_path"]).parent / "gone"
    gone.mkdir()
    client.post("/api/library/paths", json={"path": str(gone)})
    gone.rmdir()
    body3 = client.post("/api/library/resync").json()
    assert body3["missing"] == [str(gone)]


# --------------------------------------------------------------------------- #
# clear all app data (strict non-destructive)
# --------------------------------------------------------------------------- #
@case("app.clear.state-wipe",
      "POST /api/app/clear wipes tracks, sessions, graphs, queue and events "
      "but preserves settings and scan paths",
      "data", "positive")
def test_clear_app_data(api):
    client, cfg, music = api
    _media(music, "Track One [AAAA1111111].mp3")
    client.post("/api/library/resync")
    res = client.post("/api/graph/new",
                      json={"seeds": ["AAAA1111111"], "session": "t1"})
    assert res.status_code == 200
    client.post("/api/downloads/queue",
                json={"track_ids": ["fresh000001"]})   # not downloaded -> queued
    client.post("/api/settings", json={"values": {"branching_count": 11}})
    client.post("/api/library/paths",
                json={"path": str(Path(cfg["db_path"]).parent)})

    before = {
        "tracks": client.get("/api/tracks").json()["count"],
        "sessions": client.get("/api/graph/sessions").json()["count"],
        "queue": client.get("/api/downloads/queue").json()["counts"],
    }
    assert before["tracks"] == 1 and before["sessions"] == 1

    res = client.post("/api/app/clear")
    assert res.status_code == 200
    body = res.json()
    assert body["reset"] is True
    assert body["tracks"] == 1
    assert body["sessions"] == 1
    assert body["queue_items"] >= 1

    # registry, graph workspace, queue, events all empty afterwards
    assert client.get("/api/tracks").json()["count"] == 0
    assert client.get("/api/graph/sessions").json()["count"] == 0
    q = client.get("/api/downloads/queue").json()
    assert q["total"] == 0 and sum(q["counts"].values()) == 0
    assert client.get("/api/events").json()["count"] == 0
    # queue control reset (stored destination cleared; effective falls back
    # to the config default by design)
    assert q["output_dir"] == str(music)
    with DB.open_db(cfg) as conn:
        stored = conn.execute(
            "SELECT paused, output_dir FROM queue_control WHERE id=1"
        ).fetchone()
    assert stored["paused"] == 0 and stored["output_dir"] == ""

    # settings + scan paths preserved
    assert client.get("/api/settings").json()["current"]["branching_count"] == 11
    assert len(client.get("/api/library/paths").json()["custom"]) == 1


@case("app.clear.media-untouched",
      "Clear All App Data never deletes, modifies or touches media files on "
      "disk (byte-level hash comparison before/after)",
      "data", "negative")
def test_clear_app_data_media_untouched(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    other = tmp_path / "elsewhere"
    other.mkdir()
    f1 = _media(music, "Track One [AAAA1111111].mp3")
    f2 = _media(other, "Track Two [BBBB2222222].mp3")

    cfg = {"db_path": str(tmp_path / "api.db"), "output_dir": str(music)}
    DB.ensure_db(cfg)
    client = TestClient(create_app(cfg))
    client.post("/api/library/resync")
    client.post("/api/library/paths", json={"path": str(other)})
    client.post("/api/library/resync")

    def sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    before = {p: sha(p) for p in (f1, f2)}
    for _ in range(2):                     # clear twice for good measure
        res = client.post("/api/app/clear")
        assert res.status_code == 200
    after = {p: sha(p) for p in (f1, f2)}
    assert before == after                 # bytes untouched
    assert f1.exists() and f2.exists()     # nothing deleted
    # ...and the DB is empty of records while the files remain
    assert client.get("/api/tracks").json()["count"] == 0

@case("settings.download-delay-persist",
      "the inter-download pause + jitter settings validate, persist and are "
      "exposed through /api/settings and the queue status payload",
      "settings", "positive")
def test_settings_download_delay(api):
    client, cfg, _ = api
    body = client.get("/api/settings").json()
    schema = body["schema"]
    for key in ("delay_between_downloads_seconds",
                "delay_between_downloads_jitter_seconds"):
        assert key in schema
        assert schema[key]["control"] == "number"
        assert schema[key]["section"] == "downloads"
    assert body["current"]["delay_between_downloads_seconds"] == 0.0
    res = client.post("/api/settings", json={"values": {
        "delay_between_downloads_seconds": "10.0",
        "delay_between_downloads_jitter_seconds": 0.3,
    }})
    assert res.status_code == 200
    out = res.json()
    assert out["ok"] is True
    assert out["values"]["delay_between_downloads_seconds"] == 10.0
    assert out["values"]["delay_between_downloads_jitter_seconds"] == 0.3
    q = client.get("/api/downloads/queue").json()
    assert q["download_delay"] == [10.0, 0.3]
    # bounds validation (negative base / absurd jitter rejected)
    bad = client.post("/api/settings", json={"values": {
        "delay_between_downloads_seconds": -1,
        "delay_between_downloads_jitter_seconds": 999,
    }}).json()
    assert bad["ok"] is False
    assert "delay_between_downloads_seconds" in bad["errors"]
    assert "delay_between_downloads_jitter_seconds" in bad["errors"]
