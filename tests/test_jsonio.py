"""Tests for the JSON adapter layer (Pass 4)."""
import json

import pytest

from fyp2mp3 import db as DB
from fyp2mp3 import graph, jsonio, registry as R
from fyp2mp3.finder import Track

from steps import case


@pytest.fixture()
def conn():
    c = DB.connect(":memory:")
    DB.initialize(c)
    c.commit()
    yield c
    c.close()


@case("jsonio.tracks.roundtrip",
      "write_tracks_json -> read_tracks_json preserves fields",
      "jsonio", "positive")
def test_tracks_roundtrip(tmp_path):
    tracks = [Track(id="AAAAAAAAAAA", url="u1", title="A", artist="X",
                    source="radio")]
    p = tmp_path / "c.json"
    jsonio.write_tracks_json(tracks, str(p))
    out = jsonio.read_tracks_json(str(p))
    assert out[0]["id"] == "AAAAAAAAAAA"
    assert out[0]["title"] == "A"
    assert out[0]["artist"] == "X"
    assert out[0]["source"] == "radio"


@case("jsonio.tracks.tolerates-dict",
      "read_tracks_json accepts a {'tracks': [...]} wrapper",
      "jsonio", "positive")
def test_tracks_dict_wrapper(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"tracks": [{"id": "AAAAAAAAAAA", "url": "u"}]}),
                 encoding="utf-8")
    assert [t["id"] for t in jsonio.read_tracks_json(str(p))] == ["AAAAAAAAAAA"]


@case("jsonio.remember.seen",
      "remembering a pull records tracks as previously_seen",
      "jsonio", "positive")
def test_remember_tracks(conn):
    counts = jsonio.remember_tracks(conn, [Track(id="AAAAAAAAAAA", url="u",
                                                 title="A", source="radio")])
    assert counts == {"inserted": 1, "updated": 0}
    assert R.get_track(conn, "AAAAAAAAAAA")["state"] == "previously_seen"


@case("jsonio.remember.preserves-state",
      "remembering a pull never downgrades an existing downloaded track",
      "jsonio", "positive")
def test_remember_preserves_state(conn):
    R.upsert_track(conn, "AAAAAAAAAAA", state="downloaded")
    counts = jsonio.remember_tracks(
        conn, [Track(id="AAAAAAAAAAA", url="u", title="A")])
    assert counts == {"inserted": 0, "updated": 1}
    assert R.get_track(conn, "AAAAAAAAAAA")["state"] == "downloaded"


@case("jsonio.snapshot.roundtrip",
      "export -> import rebuilds a workspace in a fresh DB",
      "jsonio", "positive")
def test_graph_snapshot_roundtrip(conn):
    sid = graph.ensure_session(conn, "snap")["id"]
    # build a small graph
    R.upsert_track(conn, "RRRRRRRRRRR", title="root")
    r1 = graph.add_seed(conn, sid, "RRRRRRRRRRR")
    for t in ("AAAAAAAAAAA", "BBBBBBBBBBB"):
        R.upsert_track(conn, t, title="t-" + t)
        cid = graph.add_node(conn, sid, t)
        graph.add_edge(conn, sid, r1, cid)
    graph.discard_track(conn, sid, "DDDDDDDDDDD")

    snap = jsonio.graph_snapshot(conn, sid)
    assert set(snap["roots"]) == {"RRRRRRRRRRR"}
    assert {e["child"] for e in snap["edges"]} == {"AAAAAAAAAAA", "BBBBBBBBBBB"}
    assert snap["discards"] == ["DDDDDDDDDDD"]
    assert {t["id"] for t in snap["tracks"]} == {
        "RRRRRRRRRRR", "AAAAAAAAAAA", "BBBBBBBBBBB"}

    # import into a brand-new session + fresh connection
    c2 = DB.connect(":memory:")
    DB.initialize(c2)
    sid2 = graph.ensure_session(c2, "restored")["id"]
    stats = jsonio.import_graph_snapshot(c2, sid2, snap)
    assert stats["roots"] == 1
    assert stats["edges"] == 2
    assert stats["discards"] == 1
    assert {r["track_id"] for r in graph.roots(c2, sid2)} == {"RRRRRRRRRRR"}
    assert graph.is_discarded(c2, sid2, "DDDDDDDDDDD") is True
    # registry entries were recreated with metadata
    assert R.get_track(c2, "AAAAAAAAAAA")["title"] == "t-AAAAAAAAAAA"
    # the two children are children of the root
    root = graph.find_node_by_track(c2, sid2, "RRRRRRRRRRR")
    assert {c["track_id"] for c in graph.children_of(c2, sid2, root["id"])} == {
        "AAAAAAAAAAA", "BBBBBBBBBBB"}
    c2.close()


@case("jsonio.flat.dedupes-and-filters",
      "graph_flat returns distinct tracks, filterable by registry state",
      "jsonio", "positive")
def test_graph_flat(conn):
    sid = graph.ensure_session(conn, "s")["id"]
    R.upsert_track(conn, "AAAAAAAAAAA", title="down", state="downloaded")
    R.upsert_track(conn, "BBBBBBBBBBB", title="seen")
    R.upsert_track(conn, "CCCCCCCCCCC", title="blk", state="blacklisted")
    for t in ("AAAAAAAAAAA", "BBBBBBBBBBB", "CCCCCCCCCCC"):
        graph.add_node(conn, sid, t)

    all_rows = jsonio.graph_flat(conn, sid)
    assert len(all_rows) == 3
    by_id = {t["id"]: t for t in all_rows}
    assert by_id["AAAAAAAAAAA"]["state"] == "downloaded"
    assert by_id["AAAAAAAAAAA"]["title"] == "down"

    assert [t["id"] for t in jsonio.graph_flat(conn, sid, state="downloaded")] == [
        "AAAAAAAAAAA"]
    assert [t["id"] for t in jsonio.graph_flat(conn, sid, state="blacklisted")] == [
        "CCCCCCCCCCC"]
    assert len(jsonio.graph_flat(conn, sid, state="previously_seen")) == 1


@case("jsonio.import.clear-first",
      "import clears the existing session before rebuilding",
      "jsonio", "positive")
def test_import_clears_session(conn):
    sid = graph.ensure_session(conn, "s")["id"]
    R.upsert_track(conn, "RRRRRRRRRRR", title="stale")
    graph.add_seed(conn, sid, "RRRRRRRRRRR")  # stale content
    snap = {"tracks": [{"id": "ZZZZZZZZZZZ", "title": "new"}],
            "roots": ["ZZZZZZZZZZZ"], "edges": [], "discards": []}
    jsonio.import_graph_snapshot(conn, sid, snap)
    roots = [r["track_id"] for r in graph.roots(conn, sid)]
    assert roots == ["ZZZZZZZZZZZ"]
    assert "RRRRRRRRRRR" not in roots


@case("jsonio.snapshot.portable-ids",
      "edges in a snapshot reference track ids, not DB-local node ids",
      "jsonio", "positive")
def test_snapshot_uses_track_ids(conn):
    sid = graph.ensure_session(conn, "s")["id"]
    R.upsert_track(conn, "RRRRRRRRRRR")
    r = graph.add_seed(conn, sid, "RRRRRRRRRRR")
    R.upsert_track(conn, "AAAAAAAAAAA")
    graph.add_edge(conn, sid, r, graph.add_node(conn, sid, "AAAAAAAAAAA"))
    snap = jsonio.graph_snapshot(conn, sid)
    for e in snap["edges"]:
        assert e["parent"] == "RRRRRRRRRRR"
        assert e["child"] == "AAAAAAAAAAA"