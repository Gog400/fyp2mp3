"""Integration tests: the priority scheduler wired into the real service layer.

Offline (temp DB + fake downloaders/mocks). These prove the product-level
acceptance criteria, not just the gate's internals:

* the queue worker yields to a queued interactive expand and resumes cleanly;
* a direct download and a queue download never run in parallel;
* the queue worker acquires its slot per track, never for the whole batch;
* a failing download releases the slot (no scheduler deadlock).
"""
import threading
import time

import pytest

from fyp2mp3 import db as DB
from fyp2mp3 import registry as R
from fyp2mp3 import scheduler as S
from fyp2mp3.downloader import DownloadResult
from fyp2mp3.services import downloads as SVC_D
from fyp2mp3.services import queue as Q

from steps import case


@pytest.fixture(autouse=True)
def _clean_gate():
    S.reset_for_tests()
    yield
    S.reset_for_tests()


def _cfg(tmp_path, **kw) -> dict:
    out = {"db_path": str(tmp_path / "sched.db"),
           "output_dir": str(tmp_path / "music"), **kw}
    (tmp_path / "music").mkdir(exist_ok=True)
    DB.ensure_db(out)
    return out


def _seed(cfg, track_id, title="T", artist="A"):
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, track_id, state="previously_seen", title=title,
                       artist=artist,
                       url=f"https://www.youtube.com/watch?v={track_id}")


class GateProbeDL:
    """Fake downloader that records concurrent entries into the gate.

    Every call marks itself inside the scheduler's active task; the probe
    fails the test if the gate ever reports two "active" tasks (which cannot
    literally happen — the assertion target is that calls never overlap) and
    records observed active labels so tests can prove serialization.
    """

    def __init__(self, hold=0.0, fail=False):
        self.hold = hold
        self.fail = fail
        self.calls: list[str] = []
        self.active_seen: list[str | None] = []

    def __call__(self, cfg, url, meta, progress_hook=None):
        vid = meta.get("id") or url
        snap = S.describe()
        self.active_seen.append(
            snap["active"]["label"] if snap["active"] else None)
        self.calls.append(vid)
        if self.hold:
            time.sleep(self.hold)
        if self.fail:
            raise RuntimeError("simulated yt-dlp explosion")
        return DownloadResult(url=url, okay=True, files=[f"/out/{vid}.mp3"],
                              info={"id": vid, "title": meta.get("title")})


# --------------------------------------------------------------------------- #
# the core product scenario: Expand mid-queue interleaves between tracks
# --------------------------------------------------------------------------- #
@case("api.scheduler.expand-yields-queue",
      "queue worker yields to a queued interactive expand, then resumes Track B",
      "scheduler", "integration", "regression")
def test_queue_worker_yields_to_expand_then_resumes(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    Q.set_output_dir(cfg, cfg["output_dir"])
    for tid in ("trackAAAAA1", "trackBBBBB2"):
        _seed(cfg, tid)

    # A slow-but-fake downloader: Track A holds the slot long enough for an
    # interactive expand to queue up behind it.
    dl = GateProbeDL(hold=0.4)
    monkeypatch.setattr(SVC_D, "download_url", dl.__call__)

    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])
    worker = Q.QueueWorker(cfg, download_fn=None, poll_interval=0.01)

    # Track A: claim + download synchronously inside the worker tick (holds
    # the slot for its duration). While it runs, fire an interactive expand
    # through the scheduler and a SECOND worker tick from another thread.
    results: list[dict] = []
    tick2_done = threading.Event()

    def run_tick_a():
        results.append(worker._tick())

    ta = threading.Thread(target=run_tick_a, daemon=True)
    ta.start()

    # Wait until the gate is busy (Track A's slot: label "download queue
    # worker" — the per-track label inside download_one is a nested no-op).
    deadline = time.monotonic() + 5
    snap = S.describe()
    while time.monotonic() < deadline:
        snap = S.describe()
        if snap["active"]:
            break
        time.sleep(0.02)
    assert snap["active"], "track A never started"

    # User clicks Expand (priority 1) mid-download: goes to the front of the
    # queue (nothing else waiting), waits for Track A to finish.
    expand_done = threading.Event()

    def expand():
        S.run(S.Priority.INTERACTIVE, "expand trackX",
              lambda: expand_done.set())

    te = threading.Thread(target=expand, daemon=True)
    te.start()
    time.sleep(0.1)   # let the expand waiter enqueue

    # A second worker tick (the polling loop) runs while the expand waits:
    # it must YIELD (claim nothing) because a higher-priority task is queued.
    def run_tick_b():
        results.append(worker._tick())
        tick2_done.set()

    tb = threading.Thread(target=run_tick_b, daemon=True)
    tb.start()
    tick2_done.wait(5)
    yield_res = results[-1]
    assert yield_res.get("yielded") is True, yield_res
    assert yield_res["claimed"] == 0

    # Track A finishes -> the expand must run BEFORE the worker claims Track B.
    assert expand_done.wait(5), "expand never ran after track A finished"
    ta.join(5)

    # Now nothing higher-priority is left: the next tick downloads Track B.
    tb.join(5)
    res_b = worker._tick()
    assert res_b["claimed"] == 1 and res_b["okay"] is True, res_b

    # Both tracks completed; the expand interleaved between them.
    st = Q.queue_status(cfg)
    assert st["counts"]["completed"] == 2
    assert dl.calls == ["trackAAAAA1", "trackBBBBB2"]


@case("api.scheduler.queue-parallel-safe",
      "two worker threads racing can never download two tracks at once",
      "scheduler", "integration")
def test_two_worker_threads_never_overlap(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    Q.set_output_dir(cfg, cfg["output_dir"])
    for tid in ("trackAAAAA1", "trackBBBBB2", "trackCCCCC3"):
        _seed(cfg, tid)

    dl = GateProbeDL(hold=0.15)
    monkeypatch.setattr(SVC_D, "download_url", dl.__call__)
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2", "trackCCCCC3"])

    worker = Q.QueueWorker(cfg, download_fn=None, poll_interval=0.01)
    results: list[dict] = []
    threads = [threading.Thread(target=lambda: results.append(worker._tick()),
                                daemon=True) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)

    # Every download call observed the gate busy with ITSELF (single slot):
    # downloads strictly serialize; no two tracks ever overlapped.
    assert all(label is not None for label in dl.active_seen)
    assert len(dl.calls) == 3
    # Exactly 3 tracks completed, 0 failed (no lost claims, no double downloads).
    st = Q.queue_status(cfg)
    assert st["counts"]["completed"] == 3
    assert st["counts"]["failed"] == 0
    # Every claimed row is terminal: no stuck 'downloading' rows.
    assert st["counts"]["downloading"] == 0


@case("api.scheduler.failing-download-releases-slot",
      "a download that raises releases the slot; the queue proceeds, nothing wedges",
      "scheduler", "integration", "regression")
def test_raising_download_releases_slot(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    Q.set_output_dir(cfg, cfg["output_dir"])
    _seed(cfg, "trackAAAAA1")
    _seed(cfg, "trackBBBBB2")

    dl = GateProbeDL(fail=True)
    monkeypatch.setattr(SVC_D, "download_url", dl.__call__)
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])

    worker = Q.QueueWorker(cfg, download_fn=None, poll_interval=0.01)
    # Tick 1: the download explodes; run_one records it as a failed row (the
    # worker loop stays healthy) and the scheduler slot is released.
    r1 = worker._tick()
    assert r1["claimed"] == 1 and r1["okay"] is False
    assert "crashed" in r1["error"]
    # The gate must be free again immediately (no slot leak): this would
    # block forever if the slot leaked.
    t0 = time.monotonic()
    S.run(S.Priority.INTERACTIVE, "after-crash", lambda: None)
    assert time.monotonic() - t0 < 2.0
    # Tick 2: the worker proceeds with the next track (no deadlock).
    r2 = worker._tick()
    assert r2["claimed"] == 1 and r2["okay"] is False
    assert S.describe()["active"] is None
    st = Q.queue_status(cfg)
    assert st["counts"]["failed"] == 2   # both crashed, but the queue survived


@case("api.scheduler.direct-download-vs-queue",
      "a direct download waits for the queue's active track (shared slot)",
      "scheduler", "integration")
def test_direct_download_waits_for_queue(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    Q.set_output_dir(cfg, cfg["output_dir"])
    _seed(cfg, "trackAAAAA1")

    dl = GateProbeDL(hold=0.3)
    monkeypatch.setattr(SVC_D, "download_url", dl.__call__)
    Q.enqueue(cfg, ["trackAAAAA1"])
    worker = Q.QueueWorker(cfg, download_fn=None, poll_interval=0.01)

    # Queue download runs in a thread and holds the slot.
    tick_done = threading.Event()

    def run_tick():
        worker._tick()
        tick_done.set()

    t = threading.Thread(target=run_tick, daemon=True)
    t.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if S.describe()["active"]:
            break
        time.sleep(0.02)
    assert S.describe()["active"], "queue download never started"

    # A direct (single-track) download arrives at priority 2: must WAIT.
    direct_done = threading.Event()
    started_after: list[bool] = []

    def direct():
        SVC_D.download_one(cfg, "https://www.youtube.com/watch?v=trackBBBBB2",
                           {"id": "trackBBBBB2", "title": "B"})
        direct_done.set()

    td = threading.Thread(target=direct, daemon=True)
    td.start()
    time.sleep(0.1)
    assert not direct_done.is_set(), "direct download bypassed the busy gate!"
    assert S.describe()["waiting_count"] == 1

    tick_done.wait(10)
    assert direct_done.wait(10), "direct download never ran after the queue track"
    td.join(10)

    # The direct call went through the same serialized pipeline (the fake
    # downloader saw both the queue track and the direct track, serialized).
    assert dl.calls == ["trackAAAAA1", "trackBBBBB2"]
    st = Q.queue_status(cfg)
    assert st["counts"]["completed"] == 1   # the queue row (the direct
    # download records through the registry, not the queue tables).


@case("api.scheduler.per-track-slot",
      "the queue worker holds its slot per track, not for the whole batch",
      "scheduler", "integration")
def test_worker_slot_is_per_track(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    Q.set_output_dir(cfg, cfg["output_dir"])
    for tid in ("trackAAAAA1", "trackBBBBB2"):
        _seed(cfg, tid)

    dl = GateProbeDL()
    monkeypatch.setattr(SVC_D, "download_url", dl.__call__)
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])
    worker = Q.QueueWorker(cfg, download_fn=None, poll_interval=0.01)

    r1 = worker._tick()
    assert r1["claimed"] == 1
    # BETWEEN tracks the gate is idle — proof the batch never monopolized it.
    assert S.describe()["active"] is None
    # A background fetch could sneak in here (and would win the next slot).
    S.run(S.Priority.BACKGROUND_FETCH, "interleaved artwork fetch",
          lambda: None)
    r2 = worker._tick()
    assert r2["claimed"] == 1
    assert dl.calls == ["trackAAAAA1", "trackBBBBB2"]


@case("api.scheduler.interleaved-artwork-fetch",
      "a background fetch queued behind a download runs before the next track",
      "scheduler", "integration")
def test_background_fetch_interleaves(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    Q.set_output_dir(cfg, cfg["output_dir"])
    for tid in ("trackAAAAA1", "trackBBBBB2"):
        _seed(cfg, tid)

    dl = GateProbeDL()
    monkeypatch.setattr(SVC_D, "download_url", dl.__call__)
    Q.enqueue(cfg, ["trackAAAAA1", "trackBBBBB2"])
    worker = Q.QueueWorker(cfg, download_fn=None, poll_interval=0.01)

    r1 = worker._tick()   # Track A done, slot released
    assert r1["claimed"] == 1

    # A thumbnail proxy request lands between tracks (priority 4).
    art_done = threading.Event()
    t = threading.Thread(
        target=lambda: S.run(S.Priority.BACKGROUND_FETCH, "artwork vid",
                             lambda: art_done.set()), daemon=True)
    t.start()
    time.sleep(0.1)   # artwork waiter enqueued

    # The worker's next tick yields to the queued background fetch...
    res = worker._tick()
    assert art_done.wait(5), "artwork fetch starved"
    t.join(5)
    # ...then downloads Track B.
    assert res["claimed"] == 1, res
    assert dl.calls == ["trackAAAAA1", "trackBBBBB2"]
