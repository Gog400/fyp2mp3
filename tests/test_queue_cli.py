"""Offline CLI tests for the ``queue`` subcommand (Pass 2).

Drives ``cli.main`` exactly like the rest of test_cli_units.py (monkeypatched
``load_config`` → temp DB) and asserts the queue state that results, plus
exit codes and --json output.
"""
import json

import pytest

from fyp2mp3 import cli as C
from fyp2mp3 import db as DB
from fyp2mp3 import registry as R
from fyp2mp3.services import queue as Q

from steps import case


def _cfg(tmp_path, **kw) -> dict:
    out = {"db_path": str(tmp_path / "cli.db"),
           "output_dir": str(tmp_path / "music"), "ux": False, **kw}
    (tmp_path / "music").mkdir(exist_ok=True)
    DB.ensure_db(out)
    with DB.open_db(out) as conn:
        R.upsert_track(conn, "trackAAAAA1", state="downloaded",
                       title="Owned", artist="Alpha")
        R.upsert_track(conn, "trackBBBBB2", state="previously_seen",
                       title="Fresh", artist="Beta")
    return out


def _run(monkeypatch, cfg, argv):
    monkeypatch.setattr(C, "load_config", lambda *a, **k: cfg)
    return C.main(["--config", "nope"] + argv)


@case("cli.queue.enqueue",
      "queue enqueue adds URLs/ids and prints a summary (rc 0)",
      "cli", "queue", "positive")
def test_cli_queue_enqueue(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    rc = _run(monkeypatch, cfg, ["queue", "enqueue", "trackBBBBB2",
                                 "https://www.youtube.com/watch?v=trackCCCCC3",
                                 "trackAAAAA1"])
    assert rc == 0
    st = Q.queue_status(cfg)
    assert st["counts"]["pending"] == 2          # downloaded one was skipped
    assert {i["track_id"] for i in st["items"]} == {"trackBBBBB2",
                                                     "trackCCCCC3"}


@case("cli.queue.enqueue.empty", "queue enqueue without ids -> rc 1",
      "cli", "queue", "negative")
def test_cli_queue_enqueue_empty(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    assert _run(monkeypatch, cfg, ["queue", "enqueue"]) == 1


@case("cli.queue.list", "queue list prints item rows with status counts",
      "cli", "queue", "positive")
def test_cli_queue_list(monkeypatch, tmp_path, capsys):
    cfg = _cfg(tmp_path)
    assert _run(monkeypatch, cfg, ["queue", "enqueue", "trackBBBBB2"]) == 0
    rc = _run(monkeypatch, cfg, ["queue", "list"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "trackBBBBB2" in out and "pending" in out


@case("cli.queue.list-json", "queue list --json emits the full status dict",
      "cli", "queue", "positive")
def test_cli_queue_list_json(monkeypatch, tmp_path, capsys):
    cfg = _cfg(tmp_path)
    _run(monkeypatch, cfg, ["queue", "enqueue", "trackBBBBB2"])
    rc = _run(monkeypatch, cfg, ["queue", "list", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["pending"] == 1
    assert data["items"][0]["track_id"] == "trackBBBBB2"
    assert set(data) == {"items", "counts", "downloaded", "not_downloaded",
                         "total", "last_completed", "output_dir", "worker",
                         "download_delay"}


@case("cli.queue.pause-resume", "pause then resume via the CLI",
      "cli", "queue", "positive")
def test_cli_queue_pause_resume(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    assert _run(monkeypatch, cfg, ["queue", "pause"]) == 0
    assert Q.worker_state(cfg)["paused"] is True
    assert _run(monkeypatch, cfg, ["queue", "resume"]) == 0
    assert Q.worker_state(cfg)["paused"] is False


@case("cli.queue.cancel", "queue cancel flips pending -> cancelled",
      "cli", "queue", "positive")
def test_cli_queue_cancel(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    _run(monkeypatch, cfg, ["queue", "enqueue", "trackBBBBB2", "trackCCCCC3"])
    rc = _run(monkeypatch, cfg, ["queue", "cancel"])
    assert rc == 0
    st = Q.queue_status(cfg)
    assert st["counts"]["cancelled"] == 2 and st["counts"]["pending"] == 0


@case("cli.queue.remove", "queue remove deletes specific tracks (missing -> rc 1)",
      "cli", "queue", "positive")
def test_cli_queue_remove(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    _run(monkeypatch, cfg, ["queue", "enqueue", "trackBBBBB2", "trackCCCCC3"])
    rc = _run(monkeypatch, cfg, ["queue", "remove", "trackBBBBB2"])
    assert rc == 0
    st = Q.queue_status(cfg)
    assert {i["track_id"] for i in st["items"]} == {"trackCCCCC3"}
    # a track not in the queue -> nothing removed -> rc 1
    rc = _run(monkeypatch, cfg, ["queue", "remove", "trackZZZZZZ9"])
    assert rc == 1
    # no ids at all -> rc 1
    assert _run(monkeypatch, cfg, ["queue", "remove"]) == 1


@case("cli.queue.help-parses", "'fyp2mp3 queue --help' actions parse",
      "cli", "queue", "positive")
def test_cli_queue_parser_actions():
    for action in ("enqueue", "list", "pause", "resume", "cancel", "clear",
                   "remove"):
        args = C.build_parser().parse_args(["queue", action, "trackAAAAA1"])
        assert args.command == "queue" and args.action == action
    assert C.build_parser().parse_args(["queue", "list"]).json is False