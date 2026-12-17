"""Regression coverage for API endpoints that had no tests before the
refactoring pass: meta/version/throttle, registry deletes, event clearing,
graph read endpoints, library scan endpoints, reveal-in-finder and the
queue destination/clear controls.

All offline: temp DB, monkeypatched finder/file-manager calls.
"""
import pytest
from fastapi.testclient import TestClient

from fyp2mp3.api.app import create_app
from fyp2mp3 import db as DB, registry as R

from steps import case


@pytest.fixture()
def api(tmp_path):
    """An isolated app + client: temp DB, no real media mount."""
    cfg = {
        "db_path": str(tmp_path / "api.db"),
        "output_dir": str(tmp_path / "music"),
        "embed_metadata": True,
    }
    DB.ensure_db(cfg)
    return TestClient(create_app(cfg))


def _seed(tmp_path):
    cfg = {"db_path": str(tmp_path / "api.db")}
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, "trackAAAAA1", state="downloaded",
                       title="Inside My Mind", artist="Release",
                       url="https://www.youtube.com/watch?v=trackAAAAA1",
                       file_path="/m/a.mp3")
        R.upsert_track(conn, "trackBBBBB2", state="previously_seen",
                       title="Addiction", artist="LONOWN",
                       url="https://www.youtube.com/watch?v=trackBBBBB2")
    return cfg


# --------------------------------------------------------------------------- #
# meta endpoints
# --------------------------------------------------------------------------- #
@case("api.meta.version",
      "GET /api/version reports the package name + version",
      "api", "positive")
def test_version_endpoint(api):
    from fyp2mp3 import __version__

    body = api.get("/api/version").json()
    assert body == {"name": "fyp2mp3", "version": __version__}


@case("api.meta.throttle",
      "GET /api/throttle exposes the gate's actual timing stats",
      "api", "positive")
def test_throttle_endpoint(api):
    body = api.get("/api/throttle").json()
    for key in ("requests", "waited_seconds", "avg_seconds", "max_seconds",
                "min_gap_seconds", "effective_delay_seconds"):
        assert key in body


# --------------------------------------------------------------------------- #
# registry deletes + event log
# --------------------------------------------------------------------------- #
@case("api.tracks.delete",
      "DELETE /api/tracks/{id} removes the registry record (404 if unknown)",
      "api", "positive")
def test_delete_track(api, tmp_path):
    _seed(tmp_path)
    res = api.delete("/api/tracks/trackBBBBB2")
    assert res.status_code == 200
    assert res.json() == {"id": "trackBBBBB2", "deleted": True}
    assert api.get("/api/tracks/trackBBBBB2").status_code == 404
    # deleting an unknown track is a 404
    assert api.delete("/api/tracks/trackBBBBB2").status_code == 404


@case("api.events.clear",
      "DELETE /api/events wipes the log and resets the cursor to 0",
      "api", "positive")
def test_clear_events(api, tmp_path):
    _seed(tmp_path)
    # a state transition writes an event
    api.post("/api/tracks/trackBBBBB2/state", json={"state": "blacklisted"})
    assert api.get("/api/events").json()["count"] >= 1
    res = api.delete("/api/events")
    assert res.status_code == 200
    assert res.json() == {"cleared": 1}
    body = api.get("/api/events").json()
    assert body["count"] == 0
    # after a clear the cursor restarts from the beginning
    assert body["cursor"] is None


# --------------------------------------------------------------------------- #
# graph read endpoints
# --------------------------------------------------------------------------- #
@case("api.graph.status",
      "GET /api/graph/status reports node/edge/discard/root + registry counts",
      "api", "positive")
def test_graph_status(api, tmp_path):
    cfg = _seed(tmp_path)
    from fyp2mp3.services import graphs as SG

    SG.new_graph(cfg, ["trackAAAAA1"], session="st")
    body = api.get("/api/graph/status", params={"session": "st"}).json()
    assert body["session"] == "st"
    assert body["nodes"] == 1 and body["edges"] == 0
    assert body["roots"] == 1 and body["discards"] == 0
    assert body["registry"]["downloaded"] == 1


@case("api.graph.roots",
      "GET /api/graph/roots lists root (no-incoming-edge) tracks",
      "api", "positive")
def test_graph_roots(api, tmp_path):
    cfg = _seed(tmp_path)
    from fyp2mp3.services import graphs as SG

    SG.new_graph(cfg, ["trackAAAAA1"], session="r")
    body = api.get("/api/graph/roots", params={"session": "r"}).json()
    assert body["count"] == 1
    assert body["roots"][0]["track_id"] == "trackAAAAA1"


@case("api.graph.tree",
      "GET /api/graph/tree returns the nested CLI-shape tree",
      "api", "positive")
def test_graph_tree(api, tmp_path):
    cfg = _seed(tmp_path)
    from fyp2mp3.services import graphs as SG

    SG.new_graph(cfg, ["trackAAAAA1"], session="t")
    tree = api.get("/api/graph/tree", params={"session": "t"}).json()
    assert isinstance(tree, list) and len(tree) == 1
    assert tree[0]["node"]["track_id"] == "trackAAAAA1"
    assert tree[0]["children"] == []


@case("api.graph.mixed",
      "POST /api/graph/mixed seeds multiple roots from links + library + a "
      "recursively-scanned folder, deduped by video id",
      "api", "positive")
def test_graph_mixed(api, tmp_path):
    cfg = _seed(tmp_path)
    from fyp2mp3.services import graphs as SG

    # A folder tree with a nested subfolder; filenames carry the video ids.
    root = tmp_path / "lib"
    (root / "sub").mkdir(parents=True)
    (root / "Song A [trackAAAAA1].mp3").write_bytes(b"x")   # duplicates library
    (root / "Song C [trackCCCCC3].mp3").write_bytes(b"x")
    (root / "sub" / "Nested [trackDDDDD4].mp3").write_bytes(b"x")
    (root / "notes.txt").write_text("hi")                    # non-media, skipped
    (root / "NoId.mp3").write_bytes(b"x")                    # no id -> skipped

    # A link that matches a folder/library id (dedup) + a library id + a folder.
    body = api.post("/api/graph/mixed", json={
        "links": ["https://youtu.be/trackAAAAA1",
                  "https://www.youtube.com/watch?v=trackEEEEE5"],
        "library_ids": ["trackAAAAA1"],
        "folders": [str(root), str(tmp_path / "missing_dir")],
        "session": "mix",
        "force": True,
    })
    assert body.status_code == 200, body.text
    data = body.json()
    # Every deduped track becomes an independent root.
    assert set(data["roots"]) == {
        "trackAAAAA1", "trackCCCCC3", "trackDDDDD4", "trackEEEEE5"}
    assert data["roots_added"] == 4
    assert data["stats"]["roots"] == 4
    # trackAAAAA1 appears in library + folder + link but is added once (prefers
    # the library/downloaded metadata).
    sk = data["skipped"]
    assert sk["missing_folders"] == [str(tmp_path / "missing_dir")]
    assert sk["invalid_links"] == []
    assert sk["skipped_no_id"] == 1          # NoId.mp3
    assert sk["duplicates"] == 2             # AAAAA in link+library+folder
    # The library track metadata (downloaded) is preserved on the deduped node.
    node = next(n for n in data["nodes"] if n["id"] == "trackAAAAA1")
    assert node["data"]["downloaded"] is True
    assert node["data"]["title"] == "Inside My Mind"


@case("api.graph.mixed.empty",
      "POST /api/graph/mixed with only invalid/empty sources returns 400 and "
      "explains why nothing was imported",
      "api", "positive")
def test_graph_mixed_empty_sources(api, tmp_path):
    cfg = _seed(tmp_path)
    from fyp2mp3.services import graphs as SG

    # Missing folder only.
    r1 = api.post("/api/graph/mixed", json={
        "links": [], "library_ids": [],
        "folders": [str(tmp_path / "nope")], "session": "m", "force": True})
    assert r1.status_code == 400
    assert "do not exist" in r1.json()["error"]

    # Empty valid folder only.
    empty = tmp_path / "empty"
    empty.mkdir()
    r2 = api.post("/api/graph/mixed", json={
        "links": [], "library_ids": [],
        "folders": [str(empty)], "session": "m", "force": True})
    assert r2.status_code == 400
    assert "no supported audio files" in r2.json()["error"]


@case("api.fs.list",
      "GET /api/fs/list lists a path's immediate subdirectories for the "
      "in-app folder browser (files excluded, missing path -> home)",
      "api", "positive")
def test_fs_list(api, tmp_path):
    (tmp_path / "music").mkdir()
    (tmp_path / "music" / "nested").mkdir()
    (tmp_path / "notes.txt").write_text("hi")   # a file, must be excluded
    body = api.get("/api/fs/list", params={"path": str(tmp_path)}).json()
    assert body["path"] == str(tmp_path)
    assert "music" in body["subdirs"]
    assert "nested" not in body["subdirs"]       # only immediate subdirs
    assert "notes.txt" not in body["subdirs"]    # files excluded
    assert body["parent"] == str(tmp_path.parent)
    assert body["files"] == []                   # no filter -> no file listing

    # missing path -> starts at the user's home directory
    home = api.get("/api/fs/list").json()
    assert home["path"] and isinstance(home["subdirs"], list)

    # non-directory -> 400 with a clear message
    r = api.get("/api/fs/list", params={"path": str(tmp_path / "notes.txt")})
    assert r.status_code == 400
    assert "not a directory" in r.json()["error"]


@case("api.fs.list-files",
      "GET /api/fs/list?files=json lists matching files for the session-JSON "
      "file picker (other extensions stay out)",
      "api", "positive")
def test_fs_list_files(api, tmp_path):
    (tmp_path / "shared.json").write_text('{"tracks": []}')
    (tmp_path / "SHOUT.JSON").write_text('{"tracks": []}')
    (tmp_path / "song.mp3").write_bytes(b"\x00")
    (tmp_path / "music").mkdir()
    body = api.get("/api/fs/list",
                   params={"path": str(tmp_path), "files": "json"}).json()
    names = {f["name"] for f in body["files"]}
    assert names == {"shared.json", "SHOUT.JSON"}
    assert "music" in body["subdirs"]            # dirs still listed
    row = next(f for f in body["files"] if f["name"] == "shared.json")
    assert row["path"] == str(tmp_path / "shared.json")
    assert row["size"] == len('{"tracks": []}')


@case("api.fs.read",
      "GET /api/fs/read returns UTF-8 text for the JSON import preview and "
      "rejects missing / oversized / non-text files",
      "api", "positive")
def test_fs_read(api, tmp_path):
    doc = tmp_path / "shared.json"
    doc.write_text('{"session": "x", "tracks": []}')
    body = api.get("/api/fs/read", params={"path": str(doc)}).json()
    assert body["name"] == "shared.json"
    assert body["text"].startswith('{"session"')

    missing = api.get("/api/fs/read",
                      params={"path": str(tmp_path / "nope.json")})
    assert missing.status_code == 404

    oversized = api.get("/api/fs/read",
                        params={"path": str(doc), "max_bytes": 3})
    assert oversized.status_code == 400
    assert "file limit" in oversized.json()["error"]

    binary = tmp_path / "blob.bin"
    binary.write_bytes(b"\xff\xfe\x00\x00")
    bad = api.get("/api/fs/read", params={"path": str(binary)})
    assert bad.status_code == 400
    assert "not a UTF-8 text file" in bad.json()["error"]


# --------------------------------------------------------------------------- #
# library endpoints
# --------------------------------------------------------------------------- #
@case("api.library.tracks-filter",
      "GET /api/library/tracks filters downloaded tracks by q substring",
      "api", "positive")
def test_library_tracks_filter(api, tmp_path):
    _seed(tmp_path)
    body = api.get("/api/library/tracks").json()
    assert body["count"] == 1 and body["tracks"][0]["id"] == "trackAAAAA1"
    # a seen (not downloaded) track is never listed
    body = api.get("/api/library/tracks", params={"q": "Addiction"}).json()
    assert body["count"] == 0
    body = api.get("/api/library/tracks", params={"q": "release"}).json()
    assert body["count"] == 1   # case-insensitive artist match


@case("api.library.scan",
      "POST /api/library/scan + GET scan-preview register embedded/filename ids",
      "api", "positive")
def test_library_scan(tmp_path):
    from fyp2mp3 import metadata as M

    music = tmp_path / "music"
    music.mkdir()
    song = music / "Song [trackAAAAA1].mp3"
    song.write_bytes(b"ID3 fake")
    M.embed(str(song), {"id": "trackAAAAA1", "title": "Inside My Mind",
                        "artist": "Release", "url": "u", "source": "scan"})
    orphan = music / "no id here.mp3"
    orphan.write_bytes(b"ID3 fake")

    cfg = {"db_path": str(tmp_path / "api.db"), "output_dir": str(music)}
    client = TestClient(create_app(cfg))
    preview = client.get("/api/library/scan-preview",
                         params={"folder": str(music)}).json()
    assert preview["count"] == 2 and preview["with_id"] == 1
    res = client.post("/api/library/scan", json={"folder": str(music)})
    assert res.status_code == 200
    body = res.json()
    assert body["scanned"] == 2 and body["inserted"] == 1
    assert body["skipped_no_id"] == 1
    # the track is now downloaded in the registry with the file path
    track = client.get("/api/tracks/trackAAAAA1").json()
    assert track["state"] == "downloaded"
    assert track["file_path"] == str(song)
    # a second scan is idempotent
    body = client.post("/api/library/scan", json={"folder": str(music)}).json()
    assert body["inserted"] == 0 and body["updated"] == 1


@case("api.library.scan.bad-folder-400",
      "scanning a missing folder is a 400",
      "api", "negative")
def test_library_scan_bad_folder(api):
    res = api.post("/api/library/scan", json={"folder": str("/no/such/dir")})
    assert res.status_code == 400


# --------------------------------------------------------------------------- #
# reveal-in-finder
# --------------------------------------------------------------------------- #
@case("api.reveal.not-downloaded-400",
      "reveal is refused for tracks that are not downloaded (400)",
      "api", "negative")
def test_reveal_not_downloaded(api, tmp_path):
    _seed(tmp_path)
    res = api.post("/api/tracks/trackBBBBB2/reveal")
    assert res.status_code == 400
    assert "not downloaded" in res.json()["error"]


@case("api.reveal.missing-file-404",
      "reveal 404s when the recorded file no longer exists",
      "api", "negative")
def test_reveal_missing_file(api, tmp_path):
    _seed(tmp_path)   # file_path=/m/a.mp3 does not exist
    res = api.post("/api/tracks/trackAAAAA1/reveal")
    assert res.status_code == 404
    assert "file missing" in res.json()["error"]


@case("api.reveal.ok",
      "reveal opens the registry-recorded path via the OS file manager",
      "api", "positive")
def test_reveal_ok(api, tmp_path, monkeypatch):
    import fyp2mp3.api.app as appmod

    music = tmp_path / "music"
    music.mkdir()
    song = music / "song.mp3"
    song.write_bytes(b"ID3 fake")
    cfg = {"db_path": str(tmp_path / "api.db"), "output_dir": str(music)}
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, "trackAAAAA1", state="downloaded",
                       file_path=str(song))
    client = TestClient(create_app(cfg))
    opened = {}
    monkeypatch.setattr(appmod, "_open_in_finder",
                        lambda p: opened.update(path=p) or (True, "stub"))
    res = client.post("/api/tracks/trackAAAAA1/reveal")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True and body["detail"] == "stub"
    assert opened["path"] == song


# --------------------------------------------------------------------------- #
# queue destination + clear
# --------------------------------------------------------------------------- #
@case("api.queue.destination",
      "POST /api/downloads/destination persists the folder and clears with ''",
      "api", "queue", "positive")
def test_queue_destination(api, tmp_path):
    dest = tmp_path / "downloads"
    dest.mkdir()
    res = api.post("/api/downloads/destination", json={"folder": str(dest)})
    assert res.status_code == 200
    body = res.json()
    assert body["set"] is True
    assert body["output_dir"] == str(dest)
    # reflected in the queue status payload
    st = api.get("/api/downloads/queue").json()
    assert st["output_dir"] == str(dest)
    # empty string clears it: the payload falls back to the config default
    res = api.post("/api/downloads/destination", json={"folder": ""})
    assert res.json()["output_dir"] == ""
    st = api.get("/api/downloads/queue").json()
    assert st["output_dir"] == str(tmp_path / "music")   # config default


@case("api.queue.clear",
      "POST /api/downloads/clear deletes finished rows only",
      "api", "queue", "positive")
def test_queue_clear(api, tmp_path, monkeypatch):
    _seed(tmp_path)
    api.post("/api/downloads/queue", json={"track_ids": ["trackBBBBB2"]})
    # cancel flips the pending row to cancelled (terminal, clearable)
    api.post("/api/downloads/cancel")
    res = api.post("/api/downloads/clear")
    assert res.status_code == 200
    assert res.json()["cleared"] == 1
    st = api.get("/api/downloads/queue").json()
    assert st["total"] == 0
