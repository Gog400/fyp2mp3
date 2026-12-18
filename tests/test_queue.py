"""Offline tests for the persistent download queue (Pass 1: schema + worker).

Everything runs against a temp DB and a FAKE downloader — no YouTube, no
yt-dlp. Covers: enqueue rules (auto-clear, skip downloaded/blacklisted), the
strictly-sequential atomic claim, the worker loop (complete/fail/registry
sync), pause/resume/cancel/remove lifecycle, partial-file cleanup and stale
recovery on restart.
"""
import datetime

from fyp2mp3 import db as DB
from fyp2mp3 import registry as R
from fyp2mp3.downloader import DownloadResult
from fyp2mp3.services import queue as Q

from steps import case


def _cfg(tmp_path, **kw) -> dict:
    out = {"db_path": str(tmp_path / "q.db"),
           "output_dir": str(tmp_path / "music"), **kw}
    (tmp_path / "music").mkdir(exist_ok=True)
    DB.ensure_db(out)
    return out


def _seed(cfg, track_id, state="previously_seen", title="T",
          artist="A", url=""):
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, track_id, state=state, title=title, artist=artist,
                       url=url or f"https://www.youtube.com/watch?v={track_id}")


class FakeDL:
    """Recorded fake downloader: proves each call's url/meta and returns a
    canned outcome."""

    def __init__(self, outcome):
        self.outcome = outcome            # dict | ("ok", file) | ("fail", msg)
        self.calls = []

    def __call__(self, cfg, url, meta):
        self.calls.append((url, meta))
        vid = meta.get("id")
        outcome = self.outcome
        if isinstance(outcome, tuple) and outcome[0] == "fail":
            return DownloadResult(url=url, okay=False, error=outcome[1])
        if isinstance(outcome, tuple) and outcome[0] == "skip":
            return DownloadResult(url=url, okay=False, skipped=True,
                                  error=outcome[1])
        file = outcome if isinstance(outcome, str) else f"/out/{vid}.mp3"
        return DownloadResult(url=url, okay=True, files=[file],
                              info={"id": vid, "title": meta.get("title")})


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# enqueue rules
# --------------------------------------------------------------------------- #
@case("queue.enqueue.basic", "enqueue adds pending rows with a metadata snapshot",
      "queue", "positive")
def test_enqueue_adds_pending_rows(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg, "trackAAAAA1", title="Delta", artist="Run")
    res = Q.enqueue(cfg, ["trackAAAAA1", "https://www.youtube.com/watch?v=trackBBBBB2"])
    assert res["added"] == 2
    st = Q.queue_status(cfg)
    assert st["counts"]["pending"] == 2
    assert st["not_downloaded"] == 2 and st["downloaded"] == 0
    first = st["items"][0]
    assert first["track_id"] == "trackAAAAA1"
    assert first["title"] == "Delta" and first["artist"] == "Run"
    # unknown id still gets a queued row + a synthesized url
    second = st["items"][1]
    assert second["track_id"] == "trackBBBBB2"
    assert second["url"] == "https://www.youtube.com/watch?v=trackBBBBB2"


@case("queue.enqueue.autoclear",
      "a batch enqueued onto an idle queue auto-clears previous completed/failed",
      "queue", "positive")
def test_enqueue_auto_clears_previous_idle_batch(tmp_path):
    cfg = _cfg(tmp_path)
    Q.set_output_dir(cfg, cfg["output_dir"])   # downloads need a destination
    fake = FakeDL("ok")
    Q.enqueue(cfg, ["trackAAAAA1"])
    w = Q.QueueWorker(cfg, download_fn=fake, poll_interval=0.01)
    w._tick()  # completes trackAAAAA1 -> row stays visible as completed
    st = Q.queue_status(cfg)
    assert st["counts"]["completed"] == 1 and st["counts"]["pending"] == 0

    # fresh batch on an idle queue -> previous completed row is cleared first
    res = Q.enqueue(cfg, ["trackBBBBB2", "trackCCCCC3"])
    assert res["cleared"] == 1
    st = Q.queue_status(cfg)
    assert st["counts"]["completed"] == 0
    assert st["counts"]["pending"] == 2
    assert {i["track_id"] for i in st["items"]} == {"trackBBBBB2", "trackCCCCC3"}


@case("queue.enqueue.noautoclear_while_active",
      "adding to a busy queue must NOT clear the active batch's rows",
      "queue", "negative")
def test_enqueue_does_not_clear_while_busy(tmp_path):
    cfg = _cfg(tmp_path)
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])
    Q.claim_next(cfg)  # mark trackAAAAA1 as downloading
    res = Q.enqueue(cfg, ["trackCCCCC3"])
    assert res["cleared"] == 0
    st = Q.queue_status(cfg)
    assert st["counts"]["downloading"] == 1
    assert st["counts"]["pending"] == 2


@case("queue.enqueue.skip_blocked",
      "enqueue ignores already-downloaded and blacklisted tracks",
      "queue", "positive")
def test_enqueue_skips_downloaded_and_blacklisted(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(cfg, "trackAAAAA1", state="downloaded")
    _seed(cfg, "trackBBBBB2", state="blacklisted")
    _seed(cfg, "trackCCCCC3")  # previously_seen -> downloadable
    res = Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2", "trackCCCCC3"])
    assert res["skipped_downloaded"] == 2
    assert res["added"] == 1
    st = Q.queue_status(cfg)
    assert {i["track_id"] for i in st["items"]} == {"trackCCCCC3"}


@case("queue.enqueue.dedupe", "duplicate ids within one enqueue are added once",
      "queue", "positive")
def test_enqueue_dedupes_ids(tmp_path):
    cfg = _cfg(tmp_path)
    res = Q.enqueue(cfg, ["trackAAAAA1", "trackAAAAA1",
                           "https://www.youtube.com/watch?v=trackAAAAA1"])
    assert res["added"] == 1


@case("queue.enqueue.reenqueue-terminal",
      "active rows block re-add; terminal rows (failed/cancelled) re-enqueue to pending",
      "queue", "positive")
def test_enqueue_reenqueues_terminal_blocks_active(tmp_path):
    cfg = _cfg(tmp_path)
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])
    row = Q.claim_next(cfg)                          # A claimed -> downloading
    assert row["track_id"] == "trackAAAAA1"
    Q._finalize(cfg, row["id"], "failed", "bot wall")  # A failed, B stays pending
    # an ACTIVE (still pending) track cannot be re-added
    res = Q.enqueue(cfg, ["trackBBBBB2"])
    assert res["already_queued"] == 1 and res["added"] == 0
    # a TERMINAL (failed) track flips back to pending on a busy queue
    res2 = Q.enqueue(cfg, ["trackAAAAA1"])
    assert res2["reenqueued"] == 1 and res2["added"] == 0
    st = Q.queue_status(cfg)
    assert st["counts"]["pending"] == 2 and st["counts"]["failed"] == 0
    # ...and an idle queue auto-clears terminals, then inserts fresh
    with DB.open_db(cfg) as conn:
        conn.execute("UPDATE download_queue SET status='completed', "
                     "completed_at=? WHERE status IN ('pending','downloading')",
                     (datetime.datetime.now(datetime.timezone.utc).isoformat(),))
    res3 = Q.enqueue(cfg, ["trackDDDDDD4"])              # all terminal + idle
    assert res3["cleared"] == 2 and res3["added"] == 1


@case("queue.clear.finished",
      "clear_finished deletes completed/failed/cancelled rows and keeps queued ones",
      "queue", "positive")
def test_clear_finished(tmp_path):
    cfg = _cfg(tmp_path)
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2", "trackCCCCC3"])
    row = Q.claim_next(cfg)
    Q._finalize(cfg, row["id"], "failed", "err")        # A failed
    with DB.open_db(cfg) as conn:
        conn.execute(
            "UPDATE download_queue SET status='completed', completed_at=? "
            "WHERE track_id='trackBBBBB2'",
            (_now_iso(),))
    res = Q.clear_finished(cfg)
    assert res["cleared"] == 2
    st = Q.queue_status(cfg)
    assert st["counts"]["failed"] == 0 and st["counts"]["completed"] == 0
    assert st["counts"]["pending"] == 1                 # C untouched


@case("queue.retry.failed",
      "retry_failed flips failed rows back to pending, leaving others untouched",
      "queue", "positive")
def test_retry_failed(tmp_path):
    cfg = _cfg(tmp_path)
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2", "trackCCCCC3"])
    row = Q.claim_next(cfg)
    Q._finalize(cfg, row["id"], "failed", "bot wall")   # A failed
    with DB.open_db(cfg) as conn:
        conn.execute(
            "UPDATE download_queue SET status='completed', completed_at=? "
            "WHERE track_id='trackBBBBB2'", (_now_iso(),))
    res = Q.retry_failed(cfg)
    assert res["retried"] == 1
    st = Q.queue_status(cfg)
    assert st["counts"]["failed"] == 0
    assert st["counts"]["pending"] == 2                 # A re-queued + C pending
    assert st["counts"]["completed"] == 1               # B untouched by retry
    a = next(i for i in st["items"] if i["track_id"] == "trackAAAAA1")
    assert a["status"] == "pending" and not a["error_message"]


@case("queue.status.last_completed",
      "queue_status exposes the most recently completed track for the finder button",
      "queue", "positive")
def test_queue_status_last_completed(tmp_path):
    cfg = _cfg(tmp_path)
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])
    row = Q.claim_next(cfg)
    Q._finalize(cfg, row["id"], "completed", "")
    Q.claim_next(cfg)
    with DB.open_db(cfg) as conn:
        conn.execute("UPDATE download_queue SET status='completed', "
                     "completed_at=? WHERE status='downloading'",
                     (datetime.datetime.now(datetime.timezone.utc).isoformat(),))
    st = Q.queue_status(cfg)
    assert st["last_completed"] == "trackBBBBB2"        # completed most recently
    assert st["counts"]["completed"] == 2


# --------------------------------------------------------------------------- #
# download destination (queue-level output folder)
# --------------------------------------------------------------------------- #
@case("queue.destination.effective-default",
      "no explicit folder -> the config output_dir is the effective destination",
      "queue", "positive")
def test_destination_defaults_to_config(tmp_path):
    cfg = _cfg(tmp_path)                       # config output_dir = tmp/music
    st = Q.queue_status(cfg)
    assert st["output_dir"] == str(tmp_path / "music")
    # an explicit folder overrides the default ...
    Q.set_output_dir(cfg, "/tmp/somewhere/Music")
    st = Q.queue_status(cfg)
    assert st["output_dir"] == "/tmp/somewhere/Music"
    # ... and clearing the explicit choice falls back to the config default
    Q.set_output_dir(cfg, "  ")
    st = Q.queue_status(cfg)
    assert st["output_dir"] == str(tmp_path / "music")


@case("queue.worker.config-default",
      "without an explicit destination the worker uses the config default (no block)",
      "queue", "positive")
def test_worker_uses_config_default_without_explicit(tmp_path):
    cfg = _cfg(tmp_path)                       # config output_dir set, no explicit
    Q.enqueue(cfg, ["trackAAAAA1"])
    w = Q.QueueWorker(cfg, download_fn=FakeDL("ok"), poll_interval=0.01)
    res = w._tick()
    assert res["claimed"] == 1 and res["okay"] is True
    st = Q.queue_status(cfg)
    assert st["counts"]["completed"] == 1


@case("queue.worker.uses-destination",
      "the worker hands the chosen destination to the download pipeline",
      "queue", "positive")
def test_worker_passes_destination_folder(tmp_path):
    cfg = _cfg(tmp_path)
    dest = str(tmp_path / "songs")
    Q.set_output_dir(cfg, dest)
    Q.enqueue(cfg, ["trackAAAAA1"])

    seen = {}
    def spy(cfg, url, meta):
        seen["output_dir"] = cfg.get("output_dir")
        return DownloadResult(url=url, okay=True, files=["/x.mp3"],
                              info={"id": meta["id"]})

    Q.QueueWorker(cfg, download_fn=spy, poll_interval=0.01)._tick()
    assert seen.get("output_dir") == dest


@case("queue.worker.default-paused",
      "a freshly started worker is paused (no insta downloads, user resumes)",
      "queue", "positive")
def test_worker_start_forces_paused(tmp_path):
    cfg = _cfg(tmp_path)
    Q.enqueue(cfg, ["trackAAAAA1"])
    Q.set_output_dir(cfg, cfg["output_dir"])
    w = Q.QueueWorker(cfg, download_fn=FakeDL("ok"), poll_interval=0.01)
    w.start()                          # start() (re)sets the paused flag = 1
    assert Q.worker_state(cfg)["paused"] is True
    assert w._tick()["claimed"] == 0   # paused -> no claims
    w.stop()


# --------------------------------------------------------------------------- #
# claim / sequential execution
# --------------------------------------------------------------------------- #
@case("queue.claim.atomic", "claim marks pending->downloading and never twice",
      "queue", "positive")
def test_claim_next_is_strictly_sequential(tmp_path):
    cfg = _cfg(tmp_path)
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])
    first = Q.claim_next(cfg)
    assert first is not None and first["track_id"] == "trackAAAAA1"
    # while one is claimed, no second claim can happen (concurrency = 1)
    assert Q.claim_next(cfg) is None
    st = Q.queue_status(cfg)
    assert st["counts"]["downloading"] == 1 and st["counts"]["pending"] == 1


@case("queue.worker.sequential",
      "one tick downloads exactly one item, oldest first, writes registry",
      "queue", "positive")
def test_worker_downloads_one_at_a_time_and_syncs_registry(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    Q.set_output_dir(cfg, cfg["output_dir"])
    _seed(cfg, "trackAAAAA1", title="First", artist="One")
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])

    # Route the REAL download_one through a fake download_url so the success
    # path also exercises the write-through registry + event log.
    import fyp2mp3.services.downloads as SVC_D

    def fake_download_url(url, cfg, progress_hook=None, meta=None):
        return DownloadResult(url=url, okay=True,
                              files=["/out/trackAAAAA1.mp3"],
                              info={"id": meta["id"], "title": meta["title"]})

    monkeypatch.setattr(SVC_D, "download_url", fake_download_url)

    w = Q.QueueWorker(cfg, download_fn=None, poll_interval=0.01)  # default fn
    res = w._tick()
    assert res["claimed"] == 1 and res["okay"] is True

    st = Q.queue_status(cfg)
    assert st["counts"]["completed"] == 1 and st["counts"]["pending"] == 1

    # graph sync: the registry + event log now say downloaded
    with DB.open_db(cfg) as conn:
        track = R.get_track(conn, "trackAAAAA1")
        assert track is not None and track["state"] == "downloaded"
        assert track["file_path"] == "/out/trackAAAAA1.mp3"
        ev = R.events_for_track(conn, "trackAAAAA1")
        assert any(e["event"] == "downloaded" for e in ev)

    # next tick picks the second item
    res2 = w._tick()
    assert res2["okay"] is True
    st = Q.queue_status(cfg)
    assert st["counts"]["completed"] == 2 and st["counts"]["pending"] == 0


@case("queue.worker.fail", "a failing download records error + failed status",
      "queue", "negative")
def test_worker_records_failure(tmp_path):
    cfg = _cfg(tmp_path)
    Q.set_output_dir(cfg, cfg["output_dir"])
    Q.enqueue(cfg, ["trackAAAAA1"])
    w = Q.QueueWorker(cfg, download_fn=FakeDL(("fail", "bot wall")),
                      poll_interval=0.01)
    res = w._tick()
    assert res["okay"] is False and res["error"] == "bot wall"
    st = Q.queue_status(cfg)
    assert st["counts"]["failed"] == 1
    assert st["items"][0]["error_message"] == "bot wall"
    assert st["not_downloaded"] == 1  # failed stays as not downloaded


@case("queue.worker.skip", "a permanently-unavailable video is recorded as failed",
      "queue", "negative")
def test_worker_records_unavailable_as_failed(tmp_path):
    cfg = _cfg(tmp_path)
    Q.set_output_dir(cfg, cfg["output_dir"])
    Q.enqueue(cfg, ["trackAAAAA1"])
    w = Q.QueueWorker(cfg, download_fn=FakeDL(("skip", "video unavailable")),
                      poll_interval=0.01)
    res = w._tick()
    assert res["okay"] is False and "unavailable" in res["error"]


@case("queue.worker.paused",
      "pause stops new claims; the in-flight item is allowed to finish",
      "queue", "positive")
def test_pause_halts_pending_but_finishes_current(tmp_path):
    cfg = _cfg(tmp_path)
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])
    # claim the first item, then pause: worker must let it complete.
    row = Q.claim_next(cfg)
    assert row is not None
    Q.pause(cfg)

    w = Q.QueueWorker(cfg, download_fn=FakeDL("ok"), poll_interval=0.01)
    # A pause must not claim new work even if a tick is forced...
    r = w._tick()
    assert r["paused"] is True and r["claimed"] == 0

    # ...but the already-claimed row still finishes through run_one.
    res = Q.run_one(cfg, row, download_fn=FakeDL("ok"))
    assert res["okay"] is True
    st = Q.queue_status(cfg)
    assert st["counts"]["completed"] == 1
    assert st["counts"]["pending"] == 1
    assert st["worker"]["paused"] is True
    assert st["worker"]["running"] is False


@case("queue.resume", "resume flips paused back and lets the worker claim again",
      "queue", "positive")
def test_resume_allows_claims_again(tmp_path):
    cfg = _cfg(tmp_path)
    Q.enqueue(cfg, ["trackAAAAA1"])
    Q.pause(cfg)
    st = Q.resume(cfg)
    assert st["paused"] is False
    assert Q.claim_next(cfg) is not None  # claim succeeds now


@case("queue.cancel_all",
      "cancel_all flips pending->cancelled and cleans partial files",
      "queue", "positive")
def test_cancel_all_cancels_pending_and_cleans_partials(tmp_path):
    cfg = _cfg(tmp_path)
    # stray partial artifacts for tracks that will be CANCELLED (a live .part
    # of the in-flight row is never touched).
    (tmp_path / "music" / "Beta [trackBBBBB2].ytdl").write_text("x")
    (tmp_path / "music" / "Gamma [trackCCCCC3].part").write_text("x")
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2", "trackCCCCC3"])
    # claim the first so cancel_all sees one downloading (left alone) + 2 pending
    Q.claim_next(cfg)
    res = Q.cancel_all(cfg)
    assert res["cancelled"] == 2              # only the pending ones
    assert res["downloading_left"] == 1       # in-flight row is untouched
    assert res["cleaned"] == 2                # partial artifacts of those removed
    st = Q.queue_status(cfg)
    assert st["counts"]["cancelled"] == 2
    assert st["counts"]["downloading"] == 1
    assert not (tmp_path / "music" / "Beta [trackBBBBB2].ytdl").exists()
    assert not (tmp_path / "music" / "Gamma [trackCCCCC3].part").exists()


@case("queue.remove", "remove deletes any queue row for a track + cleans partials",
      "queue", "positive")
def test_remove_individual_row(tmp_path):
    cfg = _cfg(tmp_path)
    (tmp_path / "music" / "X [trackAAAAA1].part").write_text("x")
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])
    res = Q.remove(cfg, "trackAAAAA1")
    assert res["removed"] is True and res["cleaned"] == 1
    st = Q.queue_status(cfg)
    assert {i["track_id"] for i in st["items"]} == {"trackBBBBB2"}


@case("queue.remove.missing", "removing a track not in the queue raises NotFound",
      "queue", "negative")
def test_remove_missing_raises(tmp_path):
    cfg = _cfg(tmp_path)
    from fyp2mp3.services import NotFoundError

    try:
        Q.remove(cfg, "trackZZZZZZ9")
    except NotFoundError:
        return
    raise AssertionError("expected NotFoundError")


@case("queue.recover.stale",
      "a row left 'downloading' by a crashed run is reset to pending on start",
      "queue", "positive")
def test_worker_recovers_stale_downloading(tmp_path):
    cfg = _cfg(tmp_path)
    Q.set_output_dir(cfg, cfg["output_dir"])
    Q.enqueue(cfg, ["trackAAAAA1"])
    Q.claim_next(cfg)  # simulate a crash: row stuck in 'downloading'
    st = Q.queue_status(cfg)
    assert st["counts"]["downloading"] == 1
    w = Q.QueueWorker(cfg, download_fn=FakeDL("ok"), poll_interval=0.01)
    w._recover_stale()   # recovery is what a (re)start does to stuck rows
    w._tick()
    st = Q.queue_status(cfg)
    assert st["counts"]["pending"] == 0 and st["counts"]["downloading"] == 0
    assert st["counts"]["completed"] == 1

# --------------------------------------------------------------------------- #
# explicit inter-download pause (delay_between_downloads_seconds)
# --------------------------------------------------------------------------- #
class FixedRng:
    """Deterministic uniform() so the delay tests don't rely on randomness."""
    def __init__(self, value):
        self.value = value
        self.bounds = []

    def uniform(self, a, b):
        self.bounds.append((a, b))
        return self.value


@case("queue.delay.between-tracks",
      "the worker waits the randomized inter-download pause before claiming "
      "the next track (and the pause is stop-aware)",
      "queue", "positive")
def test_worker_delays_between_tracks(tmp_path):
    import time
    cfg = _cfg(tmp_path)
    cfg["delay_between_downloads_seconds"] = 0.18
    cfg["delay_between_downloads_jitter_seconds"] = 0.02
    Q.set_output_dir(cfg, cfg["output_dir"])
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])
    rng = FixedRng(0.12)
    w = Q.QueueWorker(cfg, download_fn=FakeDL("ok"), poll_interval=0.001,
                      rng=rng)
    t0 = time.monotonic()
    r1 = w._tick()
    assert r1["claimed"] == 1 and r1["okay"] is True
    assert len(rng.bounds) == 1
    lo, hi = rng.bounds[0]
    assert abs(lo - 0.16) < 1e-9 and abs(hi - 0.20) < 1e-9  # base ± jitter
    assert r1["next_delay"] == 0.12
    # The next `_tick` must WAIT out the pause before claiming the next track
    # (instead of claiming it immediately).
    t1 = time.monotonic()
    r2 = w._tick()
    elapsed = time.monotonic() - t1
    assert r2.get("claimed") == 1 and r2["okay"] is True
    assert elapsed >= 0.11, f"claimed after only {elapsed:.3f}s"
    assert time.monotonic() - t0 >= 0.11
    st = Q.queue_status(cfg)
    assert st["counts"]["completed"] == 2
    # no pending rows left -> no next-delay scheduled for a later track
    assert "next_delay" not in r2


@case("queue.delay.off-by-default",
      "with no configured pause the worker claims back-to-back without waiting",
      "queue", "positive")
def test_worker_no_delay_by_default(tmp_path):
    import time
    cfg = _cfg(tmp_path)
    Q.set_output_dir(cfg, cfg["output_dir"])
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])
    w = Q.QueueWorker(cfg, download_fn=FakeDL("ok"), poll_interval=0.001)
    t0 = time.monotonic()
    r1 = w._tick()
    assert r1["claimed"] == 1
    # With no pause configured the computed wait is exactly 0 and no future
    # claim time is set: the next tick must not sleep (checked directly here
    # rather than by a tight wall-clock bound, which is flaky on Windows CI).
    assert r1["next_delay"] == 0.0
    assert w._next_claim_at <= time.monotonic()
    assert w._tick()["claimed"] == 1
    # Loose backstop for a hard-coded sleep in the worker; the assertions above
    # are the real check. 1.5s of slack keeps this safe on loaded CI runners.
    assert time.monotonic() - t0 < 1.5
    assert "next_delay" not in w._tick()     # empty queue -> nothing


@case("queue.delay.status-exposes-pair",
      "GET queue status exposes the effective [base, jitter] pair for the tip",
      "queue", "positive")
def test_queue_status_exposes_download_delay(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["delay_between_downloads_seconds"] = 10.0
    cfg["delay_between_downloads_jitter_seconds"] = 0.3
    st = Q.queue_status(cfg)
    assert st["download_delay"] == [10.0, 0.3]


@case("queue.delay.stop-interrupts-wait",
      "stopping the worker wakes it out of the inter-download wait",
      "queue", "positive")
def test_worker_delay_wait_is_stop_aware(tmp_path):
    import threading
    import time
    cfg = _cfg(tmp_path)
    cfg["delay_between_downloads_seconds"] = 30.0
    cfg["delay_between_downloads_jitter_seconds"] = 0.0
    Q.set_output_dir(cfg, cfg["output_dir"])
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])
    w = Q.QueueWorker(cfg, download_fn=FakeDL("ok"), poll_interval=0.001)
    assert w._tick()["claimed"] == 1
    out = {}

    def run():
        t0 = time.monotonic()
        out["res"] = w._tick()
        out["elapsed"] = time.monotonic() - t0

    th = threading.Thread(target=run, daemon=True)
    th.start()
    time.sleep(0.12)
    w.stop()
    th.join(timeout=2.0)
    assert not th.is_alive(), "stop must interrupt the inter-download wait"
    assert out["res"].get("stopping") is True
    assert out["elapsed"] < 2.0
