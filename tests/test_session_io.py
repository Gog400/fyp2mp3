"""Offline tests for the shareable session format: export, filtering, import.

The format is the user-facing interchange document (`fyp2mp3.session`), so
these tests pin down what travels (static data only, artists included), what is
filtered (downloaded-only / blacklisted), what happens to the *receiver's* track
state, and that older/unknown files still import.
"""
import json
from pathlib import Path

import pytest

from fyp2mp3 import db as DB, registry as R, session_io
from fyp2mp3.services import graphs as SG

from steps import case


@pytest.fixture()
def cfg(tmp_path):
    c = {"db_path": str(tmp_path / "s.db"), "output_dir": str(tmp_path),
         "ux": False}
    DB.ensure_db(c)
    return c


def _seed_graph(cfg, session="shared"):
    """root -> child1 (downloaded) -> grandchild (blacklisted), + child2."""
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, "rootAAAAAAA", title="Root Song",
                       artist="Root Artist", source="seed")
        R.upsert_track(conn, "childBBBBBB", title="Child Song",
                       artist="Child Artist", source="radio")
        R.upsert_track(conn, "grandCCCCCC", title="Grand Song",
                       artist="Grand Artist", source="radio",
                       state="downloaded")
        R.upsert_track(conn, "evilDDDDDDD", title="Evil Song",
                       artist="Evil Artist", source="radio",
                       state="blacklisted")
    SG.new_graph(cfg, ["rootAAAAAAA"], session=session)
    with DB.open_db(cfg) as conn:
        s = __import__("fyp2mp3.graph", fromlist=["x"]).get_session(conn, session)
        sid = s["id"]
        g = __import__("fyp2mp3.graph", fromlist=["x"])
        n_root = g.find_node_by_track(conn, sid, "rootAAAAAAA")
        for tid in ("childBBBBBB", "grandCCCCCC", "evilDDDDDDD"):
            g.add_node(conn, sid, tid)
            child = g.find_node_by_track(conn, sid, tid)
            g.add_edge(conn, sid, n_root["id"], child["id"])
        g.discard_track(conn, sid, "childBBBBBB")
    return session


# --------------------------------------------------------------------------- #
# format
# --------------------------------------------------------------------------- #
@case("session_io.format.versioned-envelope",
      "an export is a versioned, self-describing document with static data only",
      "session_io", "positive")
def test_export_envelope(cfg):
    name = _seed_graph(cfg)
    payload = SG.export_session(cfg, name)
    assert payload["format"] == session_io.SESSION_FORMAT
    assert payload["format_version"] == session_io.SESSION_FORMAT_VERSION
    assert payload["app_version"]
    assert payload["exported_at"]
    assert payload["session"] == name
    assert payload["stats"]["tracks"] == 4
    ids = {t["id"] for t in payload["tracks"]}
    assert "grandCCCCCC" in ids
    # Artist names travel (so the importer needs no recovery pass)...
    artists = {t["id"]: t["artist"] for t in payload["tracks"]}
    assert artists["grandCCCCCC"] == "Grand Artist"
    # ...but per-install state, paths and timestamps must NOT.
    for t in payload["tracks"]:
        assert set(t) == {"id", "title", "artist", "url", "source", "album",
                          "genre"}
    assert "file_path" not in json.dumps(payload)
    # discards are off by default
    assert payload["discards"] == []


@case("session_io.format.filters",
      "downloaded-only / exclude-blacklisted / include-discards shape the export",
      "session_io", "positive")
def test_export_options(cfg):
    name = _seed_graph(cfg)
    only_dl = SG.export_session(cfg, name, downloaded_only=True)
    assert {t["id"] for t in only_dl["tracks"]} == {"grandCCCCCC"}
    assert only_dl["stats"]["filtered_out"] == 3
    # a filtered-out parent must not leave dangling edges
    assert all(e["parent"] in {"grandCCCCCC"} for e in only_dl["edges"])

    no_black = SG.export_session(cfg, name, exclude_blacklisted=True)
    assert {t["id"] for t in no_black["tracks"]} == {
        "rootAAAAAAA", "childBBBBBB", "grandCCCCCC"}

    with_disc = SG.export_session(cfg, name, include_discards=True)
    assert with_disc["discards"] == ["childBBBBBB"]


@case("session_io.parse.legacy-documents",
      "legacy snapshots, bare flat lists and unknown/newer versions still import",
      "session_io", "compat")
def test_parse_compat():
    # v0 registry-row snapshot
    legacy = {"session": "old", "tracks": [
        {"id": "trackAAAAA1", "title": "T", "artist": "A", "url": "u",
         "state": "downloaded", "file_path": "/music/x.mp3",
         "downloaded_at": "2024-01-01"}], "roots": ["trackAAAAA1"],
        "edges": [], "discards": []}
    parsed = session_io.parse_export(legacy)
    assert parsed["format_version"] == 0 and parsed["legacy"] == "snapshot"
    assert parsed["tracks"][0]["artist"] == "A"
    assert "file_path" not in parsed["tracks"][0]

    # v0 flat candidate list
    flat = [{"id": "trackBBBBB2", "title": "Flat", "artist": "B"}]
    parsed = session_io.parse_export(flat)
    assert parsed["legacy"] == "flat"
    assert parsed["roots"] == ["trackBBBBB2"]

    # a future version: import best-effort + warn, never fail
    future = dict(SG.__dict__ and {}, **{
        "format": session_io.SESSION_FORMAT, "format_version": 99,
        "app_version": "99.0",
        "tracks": [{"id": "trackCCCCC3", "title": "Future", "artist": "C",
                    "brand_new_field": {"nested": True}}],
        "roots": ["trackCCCCC3"], "edges": [], "discards": [],
    })
    parsed = session_io.parse_export(future)
    assert parsed["format_version"] == 99
    assert parsed["tracks"][0]["id"] == "trackCCCCC3"
    assert parsed["warnings"] and "newer fyp2mp3" in parsed["warnings"][0]


@case("session_io.parse.rejects-garbage",
      "a file that is not a session is rejected with a clear message",
      "session_io", "negative")
def test_parse_rejects():
    for bad in ({}, {"hello": "world"}, [1, 2, 3], "nope", None):
        with pytest.raises(ValueError):
            session_io.parse_export(bad)


@case("session_io.roots.reachable",
      "every exported track is reachable on import (isolated tracks become roots)",
      "session_io", "positive")
def test_roots_recomputed():
    payload = session_io.build_export(
        session="s",
        tracks=[{"id": "aaaaAAAAAAA"}, {"id": "bbbbBBBBBBB"}],
        edges=[], roots=["aaaaAAAAAAA"], discards=[])
    assert payload["roots"] == ["aaaaAAAAAAA", "bbbbBBBBBBB"]


# --------------------------------------------------------------------------- #
# service import
# --------------------------------------------------------------------------- #
@case("session_io.import.creates-new-session",
      "importing a shared file mints a new session and keeps the receiver's "
      "own track state",
      "session_io", "positive")
def test_import_creates_session(cfg):
    name = _seed_graph(cfg)
    payload = SG.export_session(cfg, name, include_discards=True)
    # Simulate a *source install* where more tracks were downloaded: the file
    # carries per-install state fields that the importer must ignore.
    for t in payload["tracks"]:
        t["state"] = "downloaded"
        t["file_path"] = "/music/elsewhere.mp3"

    # The receiver already has ONE of the shared tracks, downloaded itself.
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, "childBBBBBB", title="Child Song",
                       artist="Child Artist", state="downloaded")

    res = SG.import_session(cfg, payload)
    new = res["session"]
    assert new == name or new.startswith(name)     # never overwrites in place
    rows = SG.graph_rows(cfg, new)
    assert {t["id"] for t in rows["tracks"]} == {
        "rootAAAAAAA", "childBBBBBB", "grandCCCCCC", "evilDDDDDDD"}
    assert len(rows["edges"]) == 3
    assert rows["discards"] == ["childBBBBBB"]
    # The receiver's own registry decides the state: its downloaded library
    # track stays downloaded, and the source's "downloaded" never leaks onto a
    # track this install does not have.
    with DB.open_db(cfg) as conn:
        assert R.get_track(conn, "childBBBBBB")["state"] == "downloaded"
        assert R.get_track(conn, "rootAAAAAAA")["state"] == "previously_seen"
        assert not R.get_track(conn, "rootAAAAAAA")["file_path"]
    # Importing twice must not clobber: the second gets a fresh name.
    res2 = SG.import_session(cfg, payload)
    assert res2["session"] != new
    assert res2["renamed"] is True


@case("session_io.import.file-roundtrip",
      "export to a file -> import from that file rebuilds the graph",
      "session_io", "positive")
def test_file_roundtrip(cfg, tmp_path):
    name = _seed_graph(cfg)
    out = tmp_path / "shared.json"
    wrote = SG.export_session_file(cfg, str(out), name)
    assert wrote["tracks"] == 4 and wrote["format_version"] == 1
    on_disk = json.loads(Path(out).read_text(encoding="utf-8"))
    assert on_disk["format"] == session_io.SESSION_FORMAT

    res = SG.import_session_file(cfg, str(out))
    rows = SG.graph_rows(cfg, res["session"])
    assert len(rows["tracks"]) == 4
    assert res["format_version"] == 1

# --------------------------------------------------------------------------- #
# API + CLI surfaces
# --------------------------------------------------------------------------- #
@case("session_io.api.export-import",
      "POST /api/graph/export returns the shareable payload and "
      "POST /api/graph/import creates a new session from it",
      "session_io", "positive")
def test_api_roundtrip(cfg):
    from fastapi.testclient import TestClient

    from fyp2mp3.api.app import create_app

    name = _seed_graph(cfg)
    api = TestClient(create_app(cfg))

    # export (inline payload, options honoured)
    body = api.post("/api/graph/export",
                    json={"session": name, "exclude_blacklisted": True}).json()
    assert body["format"] == session_io.SESSION_FORMAT
    assert body["format_version"] == 1
    assert "evilDDDDDDD" not in {t["id"] for t in body["tracks"]}

    # import as a NEW session (never in place)
    res = api.post("/api/graph/import", json={"snapshot": body,
                                              "name": "from user two"})
    assert res.status_code == 200
    out = res.json()
    assert out["session"] == "from user two"
    assert out["stats"]["tracks"] == 3
    rows = SG.graph_rows(cfg, "from user two")
    assert len(rows["tracks"]) == 3 and rows["session"]["name"] == "from user two"

    # the legacy in-place import still works
    legacy = api.post("/api/graph/import",
                      json={"snapshot": body, "session": "inplace"})
    assert legacy.status_code == 200
    assert legacy.json()["session"] == "inplace"

    # server-side file export still works (CLI parity)
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        path = f"{td}/session.json"
        wrote = api.post("/api/graph/export",
                         json={"session": name, "path": path}).json()
        assert wrote["written"] is True and wrote["tracks"] == 4
        assert json.loads(Path(path).read_text(encoding="utf-8"))["format"] \
            == session_io.SESSION_FORMAT


@case("session_io.cli.export-import",
      "the CLI exports the versioned session JSON and imports it as a new "
      "session (never overwriting an existing one)",
      "session_io", "positive")
def test_cli_roundtrip(tmp_path, monkeypatch, capsys):
    from fyp2mp3 import cli as C

    cfg = {"db_path": str(tmp_path / "cli.db"), "ux": False,
           "output_dir": str(tmp_path / "music")}
    monkeypatch.setattr(C, "load_config", lambda *a, **k: cfg)
    DB.ensure_db(cfg)
    name = _seed_graph(cfg, session="shared")
    out = tmp_path / "shared.json"

    # export --json -> prints the shareable payload (and writes the file)
    rc = C.main(["--config", "nope", "graph", "export", str(out),
                 "--session", name, "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["format"] == session_io.SESSION_FORMAT
    assert payload["stats"]["tracks"] == 4
    assert out.exists()

    # export without --json -> writes the file and reports it
    rc = C.main(["--config", "nope", "graph", "export", str(out),
                 "--session", name])
    assert rc == 0
    assert "exported session" in capsys.readouterr().err

    # import (no --session) -> NEW session named after the file's session
    rc = C.main(["--config", "nope", "graph", "import", str(out), "--json"])
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["session"] != name and res["session"].startswith(name)
    assert res["stats"]["tracks"] == 4 and res["format_version"] == 1

    # explicit --name wins
    rc = C.main(["--config", "nope", "graph", "import", str(out),
                 "--name", "cli copy", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["session"] == "cli copy"

    # legacy: --session rebuilds that session in place
    rc = C.main(["--config", "nope", "graph", "import", str(out),
                 "--session", "inplace", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["session"] == "inplace"
