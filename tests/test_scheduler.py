"""Offline tests for the unified priority request gatekeeper / scheduler.

No YouTube, no network: these tests drive the gate directly (real threads +
timing where the ordering behavior demands it) and prove the four product
requirements:

* single concurrency (at most 1 task holds the slot);
* priority ordering (P1 runs before P3 when both are queued);
* non-preemption (an active P3 is never killed; P1 waits, then runs first);
* deadlock safety (a raising task releases the slot; the next task proceeds).
"""
import threading
import time

import pytest

from fyp2mp3 import scheduler as S
from fyp2mp3 import config as config_mod

from steps import case


@pytest.fixture(autouse=True)
def _clean_gate():
    """Every test starts and ends with an empty gate (a raising test must not
    poison the next one)."""
    S.reset_for_tests()
    yield
    S.reset_for_tests()


# --------------------------------------------------------------------------- #
# priority configuration
# --------------------------------------------------------------------------- #
@case("scheduler.priority.config",
      "priority tiers are one explicit IntEnum; lower value = higher priority",
      "scheduler", "positive")
def test_priority_config_single_source():
    assert S.Priority.INTERACTIVE == 1
    assert S.Priority.SINGLE_DOWNLOAD == 2
    assert S.Priority.DOWNLOAD_QUEUE == 3
    assert S.Priority.BACKGROUND_FETCH == 4
    # IntEnum: comparable/sortable with plain ints.
    assert S.Priority.INTERACTIVE < S.Priority.DOWNLOAD_QUEUE
    assert sorted([S.Priority.DOWNLOAD_QUEUE, S.Priority.INTERACTIVE])[0] \
        is S.Priority.INTERACTIVE
    # every tier has a human name + description (legend surfaces)
    for p in S.Priority:
        assert int(p) in S.PRIORITY_NAMES
        assert int(p) in S.PRIORITY_DESCRIPTIONS


@case("scheduler.priority.invalid-tier-rejected",
      "an unknown numeric tier raises instead of silently queueing",
      "scheduler", "negative")
def test_invalid_priority_rejected():
    with pytest.raises(ValueError):
        S.gate.acquire(99, "bogus")
    S.reset_for_tests()   # the acquire above raised before queueing, but be safe


# --------------------------------------------------------------------------- #
# single concurrency
# --------------------------------------------------------------------------- #
@case("scheduler.single-concurrency",
      "two concurrent tasks never overlap; the second starts only after the first ends",
      "scheduler", "positive")
def test_strict_single_concurrency():
    inside = threading.Event()
    can_finish = threading.Event()
    overlaps = []

    def first():
        with S.slot(S.Priority.DOWNLOAD_QUEUE, "first"):
            inside.set()
            overlaps.append("first")
            can_finish.wait(5)

    t = threading.Thread(target=first, daemon=True)
    t.start()
    assert inside.wait(5)

    started_at: list[float] = []

    def second():
        S.run(S.Priority.BACKGROUND_FETCH, "second",
              lambda: started_at.append(time.monotonic()) or overlaps.append("second"))

    t2 = threading.Thread(target=second, daemon=True)
    t2.start()
    time.sleep(0.2)
    # second must still be waiting (slot held by 'first')
    assert started_at == [] and overlaps == ["first"]
    can_finish.set()
    t.join(5)
    t2.join(5)
    # second ran after first released, never concurrent
    assert overlaps == ["first", "second"]
    assert len(started_at) == 1
    snap = S.describe()
    assert snap["active"] is None and snap["waiting_count"] == 0


@case("scheduler.queue.observed-waiters",
      "describe() exposes the active task and the ordered waiter list",
      "scheduler", "positive")
def test_describe_lists_active_and_waiters():
    release = threading.Event()
    entered = threading.Event()

    def hold():
        with S.slot(S.Priority.DOWNLOAD_QUEUE, "holder"):
            entered.set()
            release.wait(5)

    th = threading.Thread(target=hold, daemon=True)
    th.start()
    assert entered.wait(5)

    # Queue an interactive and a background waiter behind the holder; record
    # the order in which they actually EXECUTE.
    ran: list[str] = []
    done = threading.Event()

    def waiter(pri, name):
        S.run(pri, name, lambda: (ran.append(name),
                                  done.set() if len(ran) == 2 else None))

    t1 = threading.Thread(target=waiter,
                          args=(S.Priority.INTERACTIVE, "waiter-1"),
                          daemon=True)
    t1.start()
    t4 = threading.Thread(target=waiter,
                          args=(S.Priority.BACKGROUND_FETCH, "waiter-4"),
                          daemon=True)
    t4.start()
    time.sleep(0.25)   # let both enqueue behind the holder

    snap = S.describe()
    assert snap["active"]["label"] == "holder"
    assert snap["active"]["priority_name"] == "download-queue"
    assert [w["label"] for w in snap["waiting"]] == ["waiter-1", "waiter-4"]
    assert snap["waiting"][0]["priority_name"] == "interactive"

    release.set()
    th.join(5)
    assert done.wait(5)
    t1.join(5)
    t4.join(5)
    # Execution order followed the priority order, and the gate is empty again.
    assert ran == ["waiter-1", "waiter-4"]
    assert S.describe()["active"] is None


# --------------------------------------------------------------------------- #
# priority ordering + non-preemption (the core Expand-vs-queue scenario)
# --------------------------------------------------------------------------- #
@case("scheduler.interleave.expand-between-tracks",
      "queue track A finishes, queued Expand runs BEFORE the next queue track",
      "scheduler", "positive", "regression")
def test_expand_interleaves_between_queue_tracks():
    """The exact product scenario: Track A (P3) is downloading, the user
    clicks Expand (P1), Track B (P3) is next in the queue. A finishes -> B
    waits for the P1 task -> Expand runs -> then B."""
    order: list[str] = []
    a_entered = threading.Event()
    a_release = threading.Event()
    b_started = threading.Event()
    b_release = threading.Event()

    def queue_track(name: str, entered: threading.Event,
                    release: threading.Event):
        with S.slot(S.Priority.DOWNLOAD_QUEUE, name):
            order.append(f"{name}:start")
            entered.set()
            release.wait(10)
            order.append(f"{name}:end")

    # Track A holds the slot; Track B is waiting in the queue.
    ta = threading.Thread(target=queue_track,
                          args=("track-A", a_entered, a_release), daemon=True)
    ta.start()
    assert a_entered.wait(5)

    tb = threading.Thread(target=queue_track,
                          args=("track-B", b_started, b_release),
                          daemon=True)
    tb.start()
    time.sleep(0.15)   # let B enqueue behind A

    # NOW the user clicks Expand: an interactive task joins the queue.
    expand_done = threading.Event()

    def expand():
        S.run(S.Priority.INTERACTIVE, "expand node",
              lambda: (order.append("expand:run"), expand_done.set()))

    te = threading.Thread(target=expand, daemon=True)
    te.start()
    time.sleep(0.15)   # let the expand waiter enqueue ahead of B

    # A finishes -> highest-priority waiter (Expand) must run next.
    a_release.set()
    ta.join(5)
    assert expand_done.wait(5), "expand never ran after track A finished"
    # Track A started before anything else ran; Expand ran before Track B
    # (B only starts once Expand finished: wait for its body to run).
    assert order[0] == "track-A:start"
    assert b_started.wait(5), "track B never started after expand finished"
    assert order.index("expand:run") < order.index("track-B:start"), order

    # Only after Expand completes may Track B start.
    b_release.set()
    tb.join(5)
    assert order[0] == "track-A:start", order
    assert order.index("expand:run") < order.index("track-B:start"), order
    assert "track-B:end" in order


@case("scheduler.nonpreemptive.active-finishes",
      "a higher-priority request never kills the active task mid-flight",
      "scheduler", "positive", "regression")
def test_active_task_not_preempted():
    order: list[str] = []
    active_entered = threading.Event()
    active_release = threading.Event()

    def active_task():
        with S.slot(S.Priority.DOWNLOAD_QUEUE, "queue-download"):
            order.append("active:start")
            active_entered.set()
            # The active task cannot be aborted: it always appends 'end'.
            active_release.wait(10)
            order.append("active:end")

    t = threading.Thread(target=active_task, daemon=True)
    t.start()
    assert active_entered.wait(5)

    interactive_done = threading.Event()

    def interactive():
        S.run(S.Priority.INTERACTIVE, "expand",
              lambda: (order.append("interactive:run"),
                       interactive_done.set()))

    ti = threading.Thread(target=interactive, daemon=True)
    ti.start()
    time.sleep(0.15)
    # While active: the interactive task is queued, NOT running.
    assert not interactive_done.is_set()
    assert S.describe()["waiting_count"] == 1

    active_release.set()
    t.join(5)
    assert interactive_done.wait(5)
    assert order == ["active:start", "active:end", "interactive:run"]


@case("scheduler.fifo.same-priority",
      "equal-priority waiters run in arrival (FIFO) order",
      "scheduler", "positive")
def test_fifo_within_priority():
    order: list[str] = []
    release = threading.Event()
    entered = threading.Event()

    def holder():
        with S.slot(S.Priority.DOWNLOAD_QUEUE, "holder"):
            entered.set()
            release.wait(5)

    th = threading.Thread(target=holder, daemon=True)
    th.start()
    assert entered.wait(5)

    evs = [threading.Event() for _ in range(3)]

    def mk(i):
        def go():
            S.run(S.Priority.DOWNLOAD_QUEUE, f"same-{i}",
                  lambda: (order.append(f"same-{i}"), evs[i].set()))
        return go

    threads = []
    for i in range(3):
        th_i = threading.Thread(target=mk(i), daemon=True)
        th_i.start()
        threads.append(th_i)
        time.sleep(0.05)   # deterministic arrival order

    release.set()
    th.join(5)
    for ev in evs:
        assert ev.wait(5)
    for t in threads:
        t.join(5)
    assert order == ["same-0", "same-1", "same-2"]


# --------------------------------------------------------------------------- #
# deadlock safety
# --------------------------------------------------------------------------- #
@case("scheduler.deadlock.raising-task-releases",
      "a task that raises releases the slot; the next task proceeds",
      "scheduler", "positive", "regression")
def test_raising_task_releases_slot():
    class Boom(RuntimeError):
        pass

    with pytest.raises(Boom):
        S.run(S.Priority.SINGLE_DOWNLOAD, "exploding task",
              lambda: (_ for _ in ()).throw(Boom("yt-dlp exploded")))

    # The slot must be free immediately: this would block forever otherwise.
    t0 = time.monotonic()
    S.run(S.Priority.INTERACTIVE, "follow-up", lambda: None)
    assert time.monotonic() - t0 < 2.0
    assert S.describe()["active"] is None


@case("scheduler.deadlock.timeout-releases",
      "a waiter that times out is removed from the queue and raises SchedulerTimeout",
      "scheduler", "negative")
def test_wait_timeout_cleans_up():
    release = threading.Event()
    entered = threading.Event()

    def holder():
        with S.slot(S.Priority.DOWNLOAD_QUEUE, "holder"):
            entered.set()
            release.wait(10)

    th = threading.Thread(target=holder, daemon=True)
    th.start()
    assert entered.wait(5)

    with pytest.raises(S.SchedulerTimeout) as excinfo:
        S.run(S.Priority.BACKGROUND_FETCH, "impatient",
              lambda: None, timeout=0.1)
    msg = str(excinfo.value)
    assert "impatient" in msg and "holder" in msg

    # The waiter is gone: describe() shows no queued task...
    assert S.describe()["waiting_count"] == 0
    # ...and the queue is usable again once the holder releases.
    release.set()
    th.join(5)
    t0 = time.monotonic()
    S.run(S.Priority.INTERACTIVE, "after-timeout", lambda: None)
    assert time.monotonic() - t0 < 2.0


@case("scheduler.timeout.from-config",
      "the wait timeout defaults from scheduler_max_wait_seconds (clamped)",
      "scheduler", "positive")
def test_timeout_from_config():
    # explicit arg wins
    assert S._wait_timeout({"scheduler_max_wait_seconds": 999}, 7) == 7.0
    # config value used when no arg
    assert S._wait_timeout({"scheduler_max_wait_seconds": 123.0}, None) == 123.0
    # default when no config / missing key
    assert S._wait_timeout({}, None) == S.DEFAULT_MAX_WAIT_S
    assert S._wait_timeout(None, None) == S.DEFAULT_MAX_WAIT_S
    # invalid config value -> default
    assert S._wait_timeout({"scheduler_max_wait_seconds": "garbage"}, None) \
        == S.DEFAULT_MAX_WAIT_S
    # 0 = fail immediately is legal; negatives clamp to 0
    assert S._wait_timeout({"scheduler_max_wait_seconds": 0}, None) == 0.0
    assert S._wait_timeout({"scheduler_max_wait_seconds": -5}, None) == 0.0
    # hard ceiling
    assert S._wait_timeout({"scheduler_max_wait_seconds": 99999}, None) \
        == S.MAX_WAIT_CEILING_S
    assert DEFAULT_CONFIG_HAS_SCHEDULER_KEY()


def DEFAULT_CONFIG_HAS_SCHEDULER_KEY():
    from fyp2mp3.config import DEFAULT_CONFIG, CONFIG_SCHEMA
    assert "scheduler_max_wait_seconds" in DEFAULT_CONFIG
    assert "scheduler_max_wait_seconds" in CONFIG_SCHEMA
    return True


@case("scheduler.deadlock.zero-timeout-fails-fast",
      "timeout=0 fails immediately when the gate is busy (no hang)",
      "scheduler", "negative")
def test_zero_timeout_fails_fast():
    release = threading.Event()
    entered = threading.Event()

    def holder():
        with S.slot(S.Priority.DOWNLOAD_QUEUE, "holder"):
            entered.set()
            release.wait(10)

    th = threading.Thread(target=holder, daemon=True)
    th.start()
    assert entered.wait(5)

    t0 = time.monotonic()
    with pytest.raises(S.SchedulerTimeout):
        S.run(S.Priority.BACKGROUND_FETCH, "fail-fast",
              lambda: None, timeout=0)
    assert time.monotonic() - t0 < 1.0
    release.set()
    th.join(5)


@case("scheduler.reentrant.nested-slot-noop",
      "a slot holder entering nested slots does not deadlock (artwork-in-download)",
      "scheduler", "positive", "regression")
def test_reentrant_nested_acquisition():
    order: list[str] = []

    def download_with_artwork():
        with S.slot(S.Priority.DOWNLOAD_QUEUE, "download track X"):
            order.append("download:start")
            # The download pipeline fetches artwork, which holds its own
            # BACKGROUND_FETCH slot (safety net) — must be a nested no-op.
            S.run(S.Priority.BACKGROUND_FETCH, "artwork fetch",
                  lambda: order.append("artwork:nested"))
            order.append("download:end")

    S.run(S.Priority.SINGLE_DOWNLOAD, "outer", download_with_artwork)
    assert order == ["download:start", "artwork:nested", "download:end"]


@case("scheduler.reentrant.different-thread-still-waits",
      "re-entrancy is per-thread: another thread still queues (no bypass)",
      "scheduler", "negative")
def test_reentrancy_is_per_thread():
    release = threading.Event()
    entered = threading.Event()

    def holder():
        with S.slot(S.Priority.BACKGROUND_FETCH, "holder"):
            entered.set()
            release.wait(5)

    th = threading.Thread(target=holder, daemon=True)
    th.start()
    assert entered.wait(5)

    # A DIFFERENT thread at any priority must still wait — re-entrancy never
    # becomes a bypass for other threads.
    done = threading.Event()

    def other_thread():
        S.run(S.Priority.INTERACTIVE, "other thread",
              lambda: done.set())

    t2 = threading.Thread(target=other_thread, daemon=True)
    t2.start()
    time.sleep(0.15)
    assert not done.is_set(), "another thread bypassed the busy gate!"
    assert S.describe()["waiting_count"] == 1
    release.set()
    th.join(5)
    assert done.wait(5)
    t2.join(5)


# --------------------------------------------------------------------------- #
# config plumbing
# --------------------------------------------------------------------------- #
@case("scheduler.config.env-override",
      "FYP2MP3_SCHEDULER_MAX_WAIT_SECONDS overrides the wait budget",
      "scheduler", "config")
def test_env_override(monkeypatch):
    monkeypatch.setenv("FYP2MP3_SCHEDULER_MAX_WAIT_SECONDS", "42")
    cfg = config_mod.load_config(path="nope")
    assert cfg["scheduler_max_wait_seconds"] == 42.0


@case("scheduler.describe.counters",
      "describe() reports granted/wait counters for observability",
      "scheduler", "positive")
def test_describe_counters():
    before = S.describe()
    S.run(S.Priority.INTERACTIVE, "counted", lambda: None)
    after = S.describe()
    assert after["granted"] == before["granted"] + 1
    assert after["legend"]["1"]["name"] == "interactive"
    assert after["legend"]["4"]["name"] == "background-fetch"
