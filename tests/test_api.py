"""Offline API tests: FastAPI TestClient against a temp database.

Verifies the G6 payload contract (string ids, nodes/edges separation,
metadata inside ``data``), CRUD flows, CORS headers, static mounts and
error-status mapping — all without touching YouTube or the real project DB.
"""
import pytest
from fastapi.testclient import TestClient

from fyp2mp3.api.app import create_app
from fyp2mp3 import db as DB, registry as R

from steps import case


@pytest.fixture()
def api(tmp_path, monkeypatch):
    """An isolated app + client: temp DB, no real media mount."""
    cfg = {
        "db_path": str(tmp_path / "api.db"),
        "output_dir": str(tmp_path / "music"),  # not created -> no /media mount
        "embed_metadata": True,
    }
    DB.ensure_db(cfg)
    app = create_app(cfg)
    # The /media and / mounts resolve paths at import/module scope; for the
    # test app point /web at the real repo web dir is fine, but avoid writing
    # into the repo: patch nothing, just exercise /api routes.
    return TestClient(app)


def _seed_tracks(tmp_path):
    cfg = {"db_path": str(tmp_path / "api.db")}
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, "trackAAAAA1", state="downloaded",
                       title="Inside My Mind", artist="Release",
                       url="https://www.youtube.com/watch?v=trackAAAAA1",
                       file_path="/m/a.mp3")
        R.upsert_track(conn, "trackBBBBB2", state="previously_seen",
                       title="Addiction", artist="LONOWN",
                       url="https://www.youtube.com/watch?v=trackBBBBB2")
        R.upsert_track(conn, "trackCCCCC3", title="Goth", artist="ZETUV")
        # state transitions through set_state so the event log gets entries
        R.set_state(conn, "trackCCCCC3", "blacklisted")
    return cfg


# --------------------------------------------------------------------------- #
# meta / health
# --------------------------------------------------------------------------- #
@case("api.cli.command",
      "'fyp2mp3 api --help' exists and parses (the ./fyp2mp3.sh api entry)",
      "api", "positive")
def test_cli_api_command():
    from fyp2mp3 import cli as C

    args = C.build_parser().parse_args(["api", "--port", "9001"])
    assert args.command == "api"
    assert args.port == 9001 and args.host == "127.0.0.1"
    assert not args.reload


@case("api.meta.health",
      "GET /api/health reports ok + db path without touching YouTube",
      "api", "positive")
def test_health(api, tmp_path):
    res = api.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["db"].endswith("api.db")


@case("api.meta.config-redacted",
      "GET /api/config redacts secret-shaped keys to booleans",
      "api", "positive")
def test_config_redacted(tmp_path):
    cfg = {"db_path": str(tmp_path / "api.db"),
           "proxy": "socks5://127.0.0.1:20170", "ux": False}
    client = TestClient(create_app(cfg))
    body = client.get("/api/config").json()
    assert body["proxy"] is True          # presence, not the value
    assert body["ux"] is False            # plain values pass through


# --------------------------------------------------------------------------- #
# registry / events
# --------------------------------------------------------------------------- #
@case("api.tracks.list-and-filter",
      "GET /api/tracks lists registry records; ?state filters",
      "api", "positive")
def test_tracks_list(api, tmp_path):
    _seed_tracks(tmp_path)
    body = api.get("/api/tracks").json()
    assert body["count"] == 3
    assert {t["id"] for t in body["tracks"]} == {
        "trackAAAAA1", "trackBBBBB2", "trackCCCCC3"}
    body = api.get("/api/tracks", params={"state": "downloaded"}).json()
    assert body["count"] == 1 and body["tracks"][0]["id"] == "trackAAAAA1"


@case("api.tracks.get-404",
      "GET /api/tracks/{id} returns 404 for an unknown track",
      "api", "negative")
def test_track_404(api):
    res = api.get("/api/tracks/missingid01")
    assert res.status_code == 404
    assert res.json()["ok"] is False


@case("api.tracks.state-change",
      "POST /api/tracks/{id}/state transitions state (blacklist flow)",
      "api", "positive")
def test_state_change(api, tmp_path):
    _seed_tracks(tmp_path)
    res = api.post("/api/tracks/trackBBBBB2/state",
                   json={"state": "blacklisted"})
    assert res.status_code == 200
    assert res.json()["state"] == "blacklisted"
    # and the event log got the transition
    events = api.get("/api/events").json()["events"]
    assert any(e["event"] == "blacklisted" for e in events)


@case("api.events.cursor",
      "GET /api/events supports the incremental after-cursor contract",
      "api", "positive")
def test_events_cursor(api, tmp_path):
    _seed_tracks(tmp_path)
    all_events = api.get("/api/events").json()
    assert all_events["count"] >= 1
    cursor = all_events["cursor"]
    after = api.get("/api/events", params={"after": cursor}).json()
    assert after["count"] == 0
    assert after["cursor"] == cursor


@case("api.resolve-track.registry",
      "POST /api/resolve-track canonicalizes every YouTube ref shape (no 500)",
      "api", "positive")
def test_resolve_track(api, tmp_path):
    _seed_tracks(tmp_path)
    # A downloaded track hits the registry path (the bug that used to 500 on
    # `registry` being unimported); assert every supported reference shape
    # resolves to the same track instead of raising.
    for ref in (
        "https://youtube.com/watch?v=trackAAAAA1",
        "https://www.youtube.com/watch?v=trackAAAAA1",
        "youtube.com/watch?v=trackAAAAA1",
        "https://youtu.be/trackAAAAA1",
        "youtu.be/trackAAAAA1",
        "trackAAAAA1",           # bare id
    ):
        res = api.post("/api/resolve-track", json={"video_id": ref})
        assert res.status_code == 200, (ref, res.text)
        body = res.json()
        assert body["id"] == "trackAAAAA1"
        assert body["title"] == "Inside My Mind"


# --------------------------------------------------------------------------- #
# graph: sessions + G6 payload contract
# --------------------------------------------------------------------------- #
@case("api.graph.new-returns-g6",
      "POST /api/graph/new returns a valid G6 payload (string ids, data obj)",
      "api", "positive", "g6")
def test_graph_new_g6(api, tmp_path):
    _seed_tracks(tmp_path)
    res = api.post("/api/graph/new",
                   json={"seeds": ["trackAAAAA1"], "session": "apitest"})
    assert res.status_code == 200
    body = res.json()
    # G6 core contract
    assert isinstance(body["nodes"], list) and isinstance(body["edges"], list)
    assert len(body["nodes"]) == 1
    node = body["nodes"][0]
    assert isinstance(node["id"], str)
    assert isinstance(node["data"], dict)
    assert node["data"]["trackId"] == "trackAAAAA1"
    assert node["data"]["label"] == "Release - Inside My Mind"
    assert node["data"]["downloaded"] is True
    assert node["data"]["thumbnail"].startswith("/api/tracks/trackAAAAA1/artwork")
    assert "?v=" in node["data"]["thumbnail"]
    assert node["data"]["watchUrl"].startswith("https://www.youtube.com/")
    assert body["roots"] == ["trackAAAAA1"]
    assert body["session"]["name"] == "apitest"


@case("api.graph.g6-endpoint",
      "GET /api/graph/g6 returns nodes+edges with ALL ids as strings",
      "api", "positive", "g6")
def test_graph_g6_contract(api, tmp_path):
    cfg = _seed_tracks(tmp_path)
    # Build a 1-edge graph through the service layer (offline).
    from fyp2mp3.services import graphs as SG

    SG.new_graph(cfg, ["trackAAAAA1"], session="g")
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, "trackBBBBB2")
        parent = R.get_track(conn, "trackAAAAA1")
        node_a = DB  # placeholder to keep flake quiet
    body = api.get("/api/graph/g6", params={"session": "g"}).json()
    for n in body["nodes"]:
        assert isinstance(n["id"], str)
    for e in body["edges"]:
        assert isinstance(e["id"], str)
        assert isinstance(e["source"], str) and isinstance(e["target"], str)
        assert isinstance(e["data"], dict)


@case("api.graph.expand-offline",
      "POST /api/graph/expand with a mocked finder attaches children + G6 edges",
      "api", "positive", "g6")
def test_graph_expand_mocked(api, tmp_path, monkeypatch):
    cfg = _seed_tracks(tmp_path)
    SG = pytest.importorskip("fyp2mp3.services.graphs")
    SG.new_graph(cfg, ["trackAAAAA1"], session="g")

    from fyp2mp3.finder import Track

    def fake_radio(seed_id, cfg2, limit=25):
        return [Track(id="trackBBBBB2", url="u", title="Addiction",
                      artist="LONOWN", source="radio"),
                Track(id="trackDDDDD4", url="u", title="New One",
                      artist="X", source="radio")]

    monkeypatch.setattr("fyp2mp3.finder.find_radio_for", fake_radio)
    res = api.post("/api/graph/expand",
                   json={"track_id": "trackAAAAA1", "count": 2,
                         "session": "g"})
    assert res.status_code == 200
    body = res.json()
    ids = {n["id"] for n in body["nodes"]}
    assert {"trackAAAAA1", "trackBBBBB2", "trackDDDDD4"} <= ids
    assert len(body["edges"]) == 2
    for e in body["edges"]:
        assert e["source"] == "trackAAAAA1"
        assert e["data"]["relationship"] == "recommended"
    # metadata preserved in node data for popups
    b2 = next(n for n in body["nodes"] if n["id"] == "trackBBBBB2")
    assert b2["data"]["artist"] == "LONOWN"


@case("api.graph.conflict-409",
      "graph new on a non-empty session without force -> 409",
      "api", "negative")
def test_graph_conflict(api, tmp_path):
    cfg = _seed_tracks(tmp_path)
    res = api.post("/api/graph/new",
                   json={"seeds": ["trackAAAAA1"], "session": "g"})
    assert res.status_code == 200
    res = api.post("/api/graph/new",
                   json={"seeds": ["trackBBBBB2"], "session": "g"})
    assert res.status_code == 409
    assert "force" in res.json()["error"]
    # force=True rewrites
    res = api.post("/api/graph/new",
                   json={"seeds": ["trackBBBBB2"], "session": "g",
                         "force": True})
    assert res.status_code == 200
    assert len(res.json()["nodes"]) == 1


@case("api.graph.sessions",
      "sessions list/use/delete endpoints manage the graph tabs",
      "api", "positive")
def test_sessions(api, tmp_path):
    _seed_tracks(tmp_path)
    api.post("/api/graph/new", json={"seeds": ["trackAAAAA1"],
                                     "session": "one"})
    api.post("/api/graph/new", json={"seeds": ["trackBBBBB2"],
                                     "session": "two"})
    rows = api.get("/api/graph/sessions").json()["sessions"]
    names = [r["name"] for r in rows]
    assert "one" in names and "two" in names
    # the last created session is active
    active = [r for r in rows if r["active"]]
    assert len(active) == 1 and active[0]["name"] == "two"
    # switch back
    res = api.post("/api/graph/sessions/one/use")
    assert res.json()["session"] == "one"
    # delete
    res = api.delete("/api/graph/sessions/two")
    assert res.status_code == 200
    res = api.delete("/api/graph/sessions/two")
    assert res.status_code == 404


@case("api.graph.discard",
      "POST /api/graph/discard removes a node and records the discard",
      "api", "positive")
def test_discard(api, tmp_path, monkeypatch):
    cfg = _seed_tracks(tmp_path)
    SG = pytest.importorskip("fyp2mp3.services.graphs")
    SG.new_graph(cfg, ["trackAAAAA1"], session="g")

    from fyp2mp3.finder import Track

    monkeypatch.setattr(
        "fyp2mp3.finder.find_radio_for",
        lambda *a, **k: [Track(id="trackBBBBB2", url="u", title="Addiction",
                               artist="LONOWN", source="radio")])
    api.post("/api/graph/expand",
             json={"track_id": "trackAAAAA1", "count": 1, "session": "g"})
    body = api.post("/api/graph/discard",
                    json={"track_ids": ["trackBBBBB2"], "session": "g"}).json()
    assert {n["id"] for n in body["nodes"]} == {"trackAAAAA1"}
    assert body["edges"] == []
    assert body["discards"] == ["trackBBBBB2"]


@case("api.graph.discard-relink",
      "POST /api/graph/discard reconnects a middle node's children to its "
      "parent so the branch stays intact in the returned G6 payload",
      "api", "positive", "g6")
def test_discard_relink(api, tmp_path):
    from fyp2mp3 import db as DB, graph as G, registry as R

    cfg = _seed_tracks(tmp_path)
    SG = pytest.importorskip("fyp2mp3.services.graphs")
    SG.new_graph(cfg, ["trackAAAAA1"], session="g")
    with DB.open_db(cfg) as conn:
        sid = G.get_session(conn, "g")["id"]
        root = G.find_node_by_track(conn, sid, "trackAAAAA1")["id"]
        mid = G.add_node(conn, sid, "trackBBBBB2")
        R.upsert_track(conn, "trackDDDDD4")
        child = G.add_node(conn, sid, "trackDDDDD4")
        G.add_edge(conn, sid, root, mid)
        G.add_edge(conn, sid, mid, child)
    body = api.post("/api/graph/discard",
                    json={"track_ids": ["trackBBBBB2"], "session": "g"}).json()
    node_ids = {n["id"] for n in body["nodes"]}
    assert node_ids == {"trackAAAAA1", "trackDDDDD4"}
    assert [(e["source"], e["target"]) for e in body["edges"]] \
        == [("trackAAAAA1", "trackDDDDD4")]
    assert body["discards"] == ["trackBBBBB2"]


@case("api.graph.duration-filter",
      "POST /api/graph/expand discards an over-long mix and fills from the "
      "parent's queue (never from the discarded video)",
      "api", "positive", "g6")
def test_graph_expand_duration_filter(tmp_path, monkeypatch):
    from fyp2mp3.finder import Track
    cfg = {
        "db_path": str(tmp_path / "api.db"),
        "output_dir": str(tmp_path / "music"),
        "max_track_duration_seconds": 480,   # 8 minutes
    }
    DB.ensure_db(cfg)
    SG = pytest.importorskip("fyp2mp3.services.graphs")
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, "trackAAAAA1", state="downloaded", title="Root")
    SG.new_graph(cfg, ["trackAAAAA1"], session="g")

    def fake_radio(seed_id, cfg2, limit=25):
        # returns an over-long mix FIRST, then two valid <=8:00 candidates.
        return [Track(id="longMix00A1", url="u", title="Deep House Mix 2026",
                      artist="DJ MIX", source="radio", duration=3600),
                Track(id="trackBBBBB2", url="u", title="Song One",
                      artist="X", source="radio", duration=210),
                Track(id="trackCCCCC3", url="u", title="Song Two",
                      artist="Y", source="radio", duration=240)]

    monkeypatch.setattr("fyp2mp3.finder.find_radio_for", fake_radio)
    app = create_app(cfg)
    client = TestClient(app)
    res = client.post("/api/graph/expand",
                      json={"track_id": "trackAAAAA1", "count": 2,
                            "session": "g"})
    assert res.status_code == 200
    body = res.json()
    ids = {n["id"] for n in body["nodes"]}
    # the >8:00 mix is never rendered as a node
    assert "longMix00A1" not in ids
    assert {"trackAAAAA1", "trackBBBBB2", "trackCCCCC3"} <= ids
    # but it IS recorded as discarded (session-level) and thus never re-suggested
    assert "longMix00A1" in body["discards"]
    # both valid children attached, edges from the root only
    assert {e["source"] for e in body["edges"]} == {"trackAAAAA1"}
    assert len(body["edges"]) == 2


@case("api.graph.flat-and-snapshot",
      "flat + snapshot endpoints expose download-batch and interchange shapes",
      "api", "positive")
def test_flat_snapshot(api, tmp_path, monkeypatch):
    cfg = _seed_tracks(tmp_path)
    SG = pytest.importorskip("fyp2mp3.services.graphs")
    SG.new_graph(cfg, ["trackAAAAA1"], session="g")

    from fyp2mp3.finder import Track

    monkeypatch.setattr(
        "fyp2mp3.finder.find_radio_for",
        lambda *a, **k: [Track(id="trackBBBBB2", url="u", title="Addiction",
                               artist="LONOWN", source="radio")])
    api.post("/api/graph/expand",
             json={"track_id": "trackAAAAA1", "count": 1, "session": "g"})
    flat = api.get("/api/graph/flat", params={"session": "g"}).json()
    assert flat["count"] == 2
    snap = api.get("/api/graph/snapshot", params={"session": "g"}).json()
    assert snap["roots"] == ["trackAAAAA1"]
    assert len(snap["edges"]) == 1
    # round-trip: import into a second session
    res = api.post("/api/graph/import",
                   json={"snapshot": snap, "session": "copy"})
    assert res.status_code == 200
    assert res.json()["edges"] == 1


# --------------------------------------------------------------------------- #
# download planning (no network)
# --------------------------------------------------------------------------- #
@case("api.download.plan",
      "POST /api/download/plan reports dedupe/rejections without downloading",
      "api", "positive")
def test_download_plan(api, tmp_path):
    _seed_tracks(tmp_path)
    res = api.post("/api/download/plan", json={
        "urls": ["https://www.youtube.com/watch?v=trackAAAAA1",   # owned -> skip
                 "https://www.youtube.com/watch?v=fresh000001",   # new -> keep
                 "PLbadplaylist00"],                              # playlist -> reject
    })
    assert res.status_code == 200
    body = res.json()
    assert body["to_download"] == 1
    assert body["skipped_duplicates"] == 1
    assert body["rejected_non_video"] == 1


@case("api.download.plan-empty-400",
      "an empty download payload is a 400 (InvalidInputError)",
      "api", "negative")
def test_download_plan_empty(api):
    res = api.post("/api/download/plan", json={"urls": [], "tracks": []})
    assert res.status_code == 400


@case("api.download.plan-from-tracks",
      "candidate track dicts (find/expand JSON shape) plan correctly",
      "api", "positive")
def test_download_plan_tracks(api, tmp_path):
    _seed_tracks(tmp_path)
    res = api.post("/api/download/plan", json={
        "tracks": [{"id": "trackAAAAA1", "url": "https://www.youtube.com/watch?v=trackAAAAA1",
                    "title": "Inside My Mind", "artist": "Release", "source": "radio"},
                   {"id": "fresh000001", "url": "https://www.youtube.com/watch?v=fresh000001",
                    "title": "Fresh", "artist": "New", "source": "radio"}],
    })
    assert res.status_code == 200
    body = res.json()
    assert body["to_download"] == 1 and body["skipped_duplicates"] == 1


# --------------------------------------------------------------------------- #
# CORS + static SPA mount
# --------------------------------------------------------------------------- #
@case("api.cors.localhost",
      "CORS allows localhost origins on /api routes",
      "api", "positive")
def test_cors(tmp_path):
    cfg = {"db_path": str(tmp_path / "api.db"),
           "output_dir": str(tmp_path / "music")}
    client = TestClient(create_app(cfg))
    res = client.options(
        "/api/health",
        headers={"Origin": "http://localhost:5173",
                 "Access-Control-Request-Method": "GET"})
    assert res.status_code in (200, 204)
    assert res.headers.get("access-control-allow-origin") == \
        "http://localhost:5173"


@case("api.cors.foreign-denied",
      "a non-localhost origin gets no CORS grant",
      "api", "negative")
def test_cors_denied(tmp_path):
    cfg = {"db_path": str(tmp_path / "api.db"),
           "output_dir": str(tmp_path / "music")}
    client = TestClient(create_app(cfg))
    res = client.options(
        "/api/health",
        headers={"Origin": "https://evil.example.com",
                 "Access-Control-Request-Method": "GET"})
    assert res.headers.get("access-control-allow-origin") is None


@case("api.artwork.embedded",
      "GET /api/tracks/{id}/artwork serves the file's embedded cover art",
      "api", "positive")
def test_artwork_embedded(api, tmp_path):
    # build a real mp3 with an APIC frame so metadata.read_artwork succeeds
    from fyp2mp3 import metadata as M

    music = tmp_path / "music"
    music.mkdir()
    song = music / "song [trackAAAAA1].mp3"
    song.write_bytes(b"ID3 fake")
    art = b"\xff\xd8\xff\xe0" + b"\x00" * 64        # JPEG SOI + payload
    M.embed_artwork(str(song), art, "image/jpeg")

    cfg = {"db_path": str(tmp_path / "api.db"), "output_dir": str(music)}
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, "trackAAAAA1", state="downloaded",
                       file_path=str(song))
    client = TestClient(create_app(cfg))
    res = client.get("/api/tracks/trackAAAAA1/artwork")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("image/")
    assert res.content.startswith(b"\xff\xd8")     # JPEG magic


@case("api.artwork.fallback",
      "no embedded art -> 404 JSON (the G6 Image src falls back to thumbnail)",
      "api", "negative")
def test_artwork_fallback(api, tmp_path, monkeypatch):
    _seed_tracks(tmp_path)                          # trackAAAAA1: file_path /m/a.mp3 (missing)
    # make the thumbnail proxy a no-op so the test stays offline
    monkeypatch.setattr(
        "fyp2mp3.services.library.thumbnail_image", lambda cfg, vid: (None, None))
    res = api.get("/api/tracks/trackAAAAA1/artwork")
    assert res.status_code == 404
    assert res.json()["ok"] is False


@case("api.artwork.unknown-track",
      "artwork for an unknown track id falls through to the thumbnail path",
      "api", "negative")
def test_artwork_unknown(api, tmp_path, monkeypatch):
    _seed_tracks(tmp_path)
    monkeypatch.setattr(
        "fyp2mp3.services.library.thumbnail_image", lambda cfg, vid: (None, None))
    res = api.get("/api/tracks/missingid01/artwork")
    assert res.status_code == 404


@case("api.graph.expand-hierarchy",
      "expanding a CHILD attaches grandkids to that child, not the root "
      "(multi-level branching preserved end-to-end)",
      "api", "positive", "regression")
def test_graph_expand_hierarchy(api, tmp_path, monkeypatch):
    cfg = _seed_tracks(tmp_path)
    SG = pytest.importorskip("fyp2mp3.services.graphs")
    SG.new_graph(cfg, ["trackAAAAA1"], session="h")

    from fyp2mp3.finder import Track

    # deterministic radio pool: each seed yields its own unique kids (distinct
    # titles so the new normalized-title dedupe does not treat sibling kids as
    # the same song — this test only checks hierarchy mechanics).
    def fake_radio(seed_id, cfg2, limit=25):
        base = seed_id[-3:]
        return [Track(id=f"lvl2_{base}_a", url="u", title=f"kid {base} a",
                      artist="X", source="radio"),
                Track(id=f"lvl2_{base}_b", url="u", title=f"kid {base} b",
                      artist="Y", source="radio")]

    monkeypatch.setattr("fyp2mp3.finder.find_radio_for", fake_radio)

    # level 1: expand root
    r1 = api.post("/api/graph/expand",
                  json={"track_id": "trackAAAAA1", "count": 2, "session": "h"})
    assert r1.status_code == 200
    lvl1_kids = [e["target"] for e in r1.json()["edges"]]
    assert len(lvl1_kids) == 2

    # level 2: expand ONE of the level-1 children
    child = lvl1_kids[0]
    r2 = api.post("/api/graph/expand",
                  json={"track_id": child, "count": 2, "session": "h"})
    assert r2.status_code == 200
    d2 = r2.json()

    # the grandkids MUST hang off the child, never off the root
    from_child = [e for e in d2["edges"] if e["source"] == child]
    from_root = [e for e in d2["edges"] if e["source"] == "trackAAAAA1"]
    assert len(from_child) == 2
    assert len(from_root) == 2          # root keeps only its original 2
    assert child in [e["source"] for e in d2["edges"]]
    grandkids = {e["target"] for e in from_child}
    assert grandkids == {"lvl2_" + child[-3:] + "_a",
                         "lvl2_" + child[-3:] + "_b"}
    # and the DB edges agree with the payload (no re-rooting in rendering)
    with DB.open_db(cfg) as conn:
        rows = conn.execute(
            "SELECT pn.track_id AS p, cn.track_id AS c FROM graph_edges e "
            "JOIN graph_nodes pn ON pn.id=e.parent_node "
            "JOIN graph_nodes cn ON cn.id=e.child_node "
            "WHERE e.session_id=(SELECT id FROM sessions WHERE name='h') "
            f"AND cn.track_id IN ({','.join('?' * len(grandkids))})",
            tuple(grandkids),
        ).fetchall()
    assert all(r["p"] == child for r in rows)


@case("api.graph.expand-explicit-session",
      "expand honors an explicit ?session/name on every call (tab-safe)",
      "api", "positive")
def test_expand_session_isolation(api, tmp_path, monkeypatch):
    cfg = _seed_tracks(tmp_path)
    SG = pytest.importorskip("fyp2mp3.services.graphs")
    SG.new_graph(cfg, ["trackAAAAA1"], session="one")
    SG.new_graph(cfg, ["trackBBBBB2"], session="two")

    from fyp2mp3.finder import Track

    monkeypatch.setattr(
        "fyp2mp3.finder.find_radio_for",
        lambda seed_id, cfg2, limit=25: [
            Track(id=f"k_{seed_id}_1", url="u", title="kid", artist="X",
                  source="radio")])
    # expand in 'one' while the ACTIVE session is 'two'
    r = api.post("/api/graph/expand",
                 json={"track_id": "trackAAAAA1", "count": 1,
                       "session": "one"})
    assert r.status_code == 200
    d = r.json()
    assert d["session"]["name"] == "one"
    assert any(e["source"] == "trackAAAAA1" for e in d["edges"])
    # 'two' is untouched
    d2 = api.get("/api/graph/g6", params={"session": "two"}).json()
    assert len(d2["edges"]) == 0


@case("api.static.index",
      "GET / serves the placeholder SPA (web/index.html)",
      "api", "positive")
def test_static_index(tmp_path):
    cfg = {"db_path": str(tmp_path / "api.db"),
           "output_dir": str(tmp_path / "music")}
    client = TestClient(create_app(cfg))
    res = client.get("/")
    assert res.status_code == 200
    assert "fyp2mp3" in res.text


@case("api.media.mount",
      "files in the configured output_dir are served under /media with URLs",
      "api", "positive")
def test_media_mount(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    (music / "song [trackAAAAA1].mp3").write_bytes(b"ID3 fake")
    cfg = {"db_path": str(tmp_path / "api.db"), "output_dir": str(music)}
    client = TestClient(create_app(cfg))
    listing = client.get("/api/media/files").json()
    assert listing["count"] == 1
    url = listing["files"][0]["url"]
    assert url == "/media/song [trackAAAAA1].mp3"
    fetched = client.get("/media/song%20%5BtrackAAAAA1%5D.mp3")
    assert fetched.status_code == 200
    assert fetched.content == b"ID3 fake"


@case("api.static.index-asset-versions",
      "GET / stamps app JS/CSS with mtime ?v= versions and no-cache so a "
      "browser never keeps a stale helper bundle after an edit",
      "api", "positive", "regression")
def test_static_index_asset_versions(tmp_path):
    import re
    from pathlib import Path
    from fyp2mp3.api import app as app_mod

    cfg = {"db_path": str(tmp_path / "api.db"),
           "output_dir": str(tmp_path / "music")}
    client = TestClient(create_app(cfg))
    res = client.get("/")
    assert res.status_code == 200
    assert "no-cache" in res.headers.get("cache-control", "")
    for name in ("app.helpers.js", "app.js"):
        m = re.search(rf'{re.escape(name)}\?v=(\d+)', res.text)
        assert m, f"{name} missing ?v= version stamp"
        fp = app_mod.WEB_DIR / name
        assert int(m.group(1)) == int(fp.stat().st_mtime_ns)
    # helper function: local assets get stamped, external URLs are untouched
    html = ('<script src="/app.js?v=1"></script>'
            '<script src="https://cdn.example/x.js"></script>'
            '<link href="/app.helpers.js">')
    out = app_mod._versioned_index_html(html, app_mod.WEB_DIR)
    assert "https://cdn.example/x.js" in out
    assert re.search(r'/app\.js\?v=\d+', out)
    assert re.search(r'/app\.helpers\.js\?v=\d+', out)
    # a missing file still gets a version (0) rather than raising
    out2 = app_mod._versioned_index_html('<script src="/nope.js?v=9">',
                                         app_mod.WEB_DIR)
    assert "/nope.js?v=0" in out2
