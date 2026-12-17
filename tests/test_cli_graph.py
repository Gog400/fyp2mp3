"""Regression tests for the ``fyp2mp3 graph`` CLI subcommand.

The graph workflows were previously only exercised through the service layer
and the API; these pin the CLI's argument shaping and its rendered output so a
service-layer refactor cannot silently change the user-facing command.
"""
import json

import pytest

from fyp2mp3 import cli as C
from fyp2mp3 import db as DB, registry as R

from steps import case


@pytest.fixture()
def graph_cfg(tmp_path, monkeypatch):
    cfg = {"db_path": str(tmp_path / "graph.db"), "ux": False,
           "output_dir": str(tmp_path / "music")}
    monkeypatch.setattr(C, "load_config", lambda *a, **k: cfg)
    DB.ensure_db(cfg)
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, "trackAAAAA1", state="downloaded",
                       title="Root Song", artist="Root Artist",
                       url="https://www.youtube.com/watch?v=trackAAAAA1")
    return cfg


def _run(cfg, *argv, capsys=None):
    rc = C.main(["--config", "nope", *argv])
    out = capsys.readouterr() if capsys else None
    return rc, (out.out + out.err) if out else ""


@case("cli.graph.new-seeds",
      "'graph new' seeds a workspace and prints the seeded root count",
      "cli", "graph", "positive")
def test_cli_graph_new(graph_cfg, capsys):
    rc, out = _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w1",
                   capsys=capsys)
    assert rc == 0
    assert "seeded with 1 root" in out
    st = C.main(["--config", "nope", "graph", "status", "--session", "w1"])
    assert st == 0


@case("cli.graph.new-url-seed",
      "'graph new' canonicalizes a YouTube URL seed to its video id",
      "cli", "graph", "positive")
def test_cli_graph_new_url_seed(graph_cfg, capsys):
    rc, out = _run(graph_cfg, "graph", "new",
                   "https://www.youtube.com/watch?v=trackAAAAA1",
                   "--session", "w2", capsys=capsys)
    assert rc == 0
    st = json.loads(_json_status(graph_cfg, "w2"))
    assert st["nodes"] == 1


@case("cli.graph.new-conflict-aborts",
      "'graph new' on a non-empty session without --force aborts with rc 1",
      "cli", "graph", "negative")
def test_cli_graph_new_conflict(graph_cfg, capsys, monkeypatch):
    _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w3",
         capsys=capsys)
    monkeypatch.setattr(C.sys.stdin, "isatty", lambda: False)  # never prompt
    rc, out = _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w3",
                   capsys=capsys)
    assert rc == 1
    assert "abort" in out and "unchanged" in out


@case("cli.graph.new-force-rewrites",
      "'graph new --force' rewrites the existing session",
      "cli", "graph", "positive")
def test_cli_graph_new_force(graph_cfg, capsys):
    _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w4",
         capsys=capsys)
    rc, out = _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w4",
                   "--force", capsys=capsys)
    assert rc == 0


@case("cli.graph.expand-mocked",
      "'graph expand' attaches mocked recommendations and reports the summary",
      "cli", "graph", "positive")
def test_cli_graph_expand(graph_cfg, capsys, monkeypatch):
    from fyp2mp3.finder import Track

    _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w5",
         capsys=capsys)
    monkeypatch.setattr(
        "fyp2mp3.finder.find_radio_for",
        lambda seed_id, cfg2, limit=25: [
            Track(id="trackBBBBB2", url="u", title="Addiction",
                  artist="LONOWN", source="radio")])
    rc, out = _run(graph_cfg, "graph", "expand", "trackAAAAA1",
                   "--session", "w5", capsys=capsys)
    assert rc == 0
    assert "attached 1 child" in out


@case("cli.graph.expand-json",
      "'graph expand --json' emits parent + summary + attached tracks",
      "cli", "graph", "json")
def test_cli_graph_expand_json(graph_cfg, capsys, monkeypatch):
    from fyp2mp3.finder import Track

    _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w6",
         capsys=capsys)
    monkeypatch.setattr(
        "fyp2mp3.finder.find_radio_for",
        lambda seed_id, cfg2, limit=25: [
            Track(id="trackBBBBB2", url="u", title="Addiction",
                  artist="LONOWN", source="radio")])
    rc = C.main(["--config", "nope", "graph", "expand", "trackAAAAA1",
                 "--session", "w6", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["parent"] == "trackAAAAA1"
    assert len(payload["attached"]) == 1
    assert payload["new_nodes"] == 1
    assert {t["id"] for t in payload["attached"]} == {"trackBBBBB2"}


@case("cli.graph.show-renders-tree",
      "'graph show' renders the workspace tree with track ids and state",
      "cli", "graph", "positive")
def test_cli_graph_show(graph_cfg, capsys, monkeypatch):
    from fyp2mp3.finder import Track

    _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w7",
         capsys=capsys)
    monkeypatch.setattr(
        "fyp2mp3.finder.find_radio_for",
        lambda seed_id, cfg2, limit=25: [
            Track(id="trackBBBBB2", url="u", title="Addiction",
                  artist="LONOWN", source="radio")])
    _run(graph_cfg, "graph", "expand", "trackAAAAA1", "--session", "w7",
         capsys=capsys)
    rc, out = _run(graph_cfg, "graph", "show", "--session", "w7", capsys=capsys)
    assert rc == 0
    assert "Root Song - Root Artist" in out
    assert "[trackAAAAA1|downloaded]" in out
    assert "[trackBBBBB2|previously_seen]" in out


@case("cli.graph.list-sessions",
      "'graph list' marks the active session and shows node counts",
      "cli", "graph", "positive")
def test_cli_graph_list(graph_cfg, capsys):
    _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w8",
         capsys=capsys)
    rc, out = _run(graph_cfg, "graph", "list", capsys=capsys)
    assert rc == 0
    assert "* w8" in out


@case("cli.graph.use-switches-active",
      "'graph use' switches the active session",
      "cli", "graph", "positive")
def test_cli_graph_use(graph_cfg, capsys):
    _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w9a",
         capsys=capsys)
    _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w9b",
         capsys=capsys)
    rc, out = _run(graph_cfg, "graph", "use", "--session", "w9a", capsys=capsys)
    assert rc == 0
    assert "current session is now 'w9a'" in out


@case("cli.graph.delete-session",
      "'graph delete' removes a session (missing -> rc 1)",
      "cli", "graph", "positive")
def test_cli_graph_delete(graph_cfg, capsys):
    _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w10",
         capsys=capsys)
    rc, out = _run(graph_cfg, "graph", "delete", "--session", "w10",
                   capsys=capsys)
    assert rc == 0
    assert "deleted session 'w10'" in out
    rc, out = _run(graph_cfg, "graph", "delete", "--session", "w10",
                   capsys=capsys)
    assert rc == 1


@case("cli.graph.discard",
      "'graph discard' removes the node and records the session discard",
      "cli", "graph", "positive")
def test_cli_graph_discard(graph_cfg, capsys, monkeypatch):
    from fyp2mp3.finder import Track

    _run(graph_cfg, "graph", "new", "trackAAAAA1", "--session", "w11",
         capsys=capsys)
    monkeypatch.setattr(
        "fyp2mp3.finder.find_radio_for",
        lambda seed_id, cfg2, limit=25: [
            Track(id="trackBBBBB2", url="u", title="Addiction",
                  artist="LONOWN", source="radio")])
    _run(graph_cfg, "graph", "expand", "trackAAAAA1", "--session", "w11",
         capsys=capsys)
    rc, out = _run(graph_cfg, "graph", "discard", "trackBBBBB2",
                   "--session", "w11", capsys=capsys)
    assert rc == 0
    assert "discarded 1 node" in out
    _, out = _run(graph_cfg, "graph", "show", "--session", "w11", capsys=capsys)
    assert "trackBBBBB2" not in out


def _json_status(cfg, session: str) -> str:
    """Run 'graph status --json' and capture stdout (needs capsys-free IO)."""
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        C.main(["--config", "nope", "graph", "status", "--session", session,
                "--json"])
    return buf.getvalue()
