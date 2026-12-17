"""Unified priority request gatekeeper / single-concurrency scheduler.

WHY THIS EXISTS
---------------
Multiple YouTube/network operations used to run concurrently: the background
download-queue worker, interactive graph actions (``Expand``), direct
single-track downloads, and passive metadata / artwork fetches. Parallel
requests to YouTube/yt-dlp clash — they trip the bot wall, fail with
rate-limit errors and break shared state. The throttle gate (``throttle.py``)
only *paces* individual HTTP requests; it does not stop two whole operations
from running at the same time. This module is that missing outer layer:

    **At most ONE YouTube-facing task may execute per process at any moment.**

HOW IT WORKS
------------
Every YouTube-facing operation wraps its network work in a scheduler slot::

    from .. import scheduler

    result = scheduler.run(
        scheduler.Priority.SINGLE_DOWNLOAD,
        f"single download {vid}",
        lambda: download_url(url, cfg),
        cfg=cfg,
    )

or, for a block of code::

    with scheduler.slot(scheduler.Priority.BACKGROUND_FETCH, "artwork x"):
        ...

* **Strict single concurrency** — one process-wide execution slot. At most one
  task holds it; everything else waits in the priority queue. Zero
  parallelism: no background fetch, queue download or parallel expand can
  bypass the lock.
* **Priority queue** — waiters are ordered by :class:`Priority` (lower numeric
  value = higher priority, then FIFO by arrival). When the slot frees, the
  highest-priority waiter runs next.
* **Non-preemptive** — the active task is never killed or aborted mid-flight.
  A higher-priority request that arrives mid-download (e.g. ``Expand`` while a
  queue track is downloading) waits for the active task to finish — success
  OR failure — and then runs *before* the queue worker may start its next
  track.
* **Deadlock-safe** — the slot is always released in a ``finally``: a task
  that raises, times out or is cancelled never wedges the scheduler; the next
  highest-priority task proceeds.
* **Re-entrant** — a thread that already holds a slot can enter nested slots
  (e.g. a download embedding artwork calls ``fetch_artwork``, which acquires
  its own background-fetch slot). Nested acquisitions are no-ops that keep the
  outer slot, so layered safety nets at lower levels can never deadlock
  against the slot an outer caller already holds.

PRIORITY CONFIGURATION
----------------------
:class:`Priority` below is THE single, obvious place to define or tune the
tiers (lower value = runs sooner). Change a numeric value or add a tier and
every ``scheduler.run`` call site picks it up automatically — the scheduling
logic never hard-codes a tier. Call sites live in ``services/discovery.py``,
``services/graphs.py``, ``services/downloads.py``, ``services/queue.py``,
``services/library.py`` and safety nets in ``finder.py`` / ``downloader.py``.

WAITING / TIMEOUTS
------------------
A waiter waits up to ``scheduler_max_wait_seconds`` (config; default 300s,
``0`` = fail immediately when the gate is busy, ceiling 3600s). Exceeding it
raises :class:`SchedulerTimeout`, which the HTTP layer maps to 503 so the
frontend can show "busy" instead of hanging. The default is deliberately
generous: an interactive Expand must be able to wait out one active track
download (typically well under 90s).

Cross-process note: the gate serializes one *process*. The CLI is a separate
process by design, so a CLI download and the API server's queue worker can
still overlap at YouTube; the persisted queue claims (atomic ``UPDATE``) plus
the throttle gate remain the cross-process safety layers. Within the serving
process — API endpoints + background workers + the frontend — nothing runs
in parallel.
"""
from __future__ import annotations

import enum
import itertools
import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# ===========================================================================
# PRIORITY CONFIGURATION — the ONE place to define / tune task priorities.
#
# Lower numeric value = higher priority = runs sooner. To reorder the
# hierarchy, change a value (e.g. make background fetches outrank the download
# queue by swapping 3 and 4) or add a new tier (e.g. ``ADMIN = 0``); every
# call site references the enum member, never the raw number, so no scheduling
# logic needs to change. Two tasks with the SAME priority run in arrival
# (FIFO) order.
# ===========================================================================
class Priority(enum.IntEnum):
    # User-triggered interactive graph actions: node Expand, root-node lookup /
    # paste-URL resolve. The user is staring at a spinner — nothing may jump
    # ahead of these except another interactive request (FIFO among them).
    INTERACTIVE = 1
    # Immediate single-track (or small batch) downloads triggered directly by
    # the user from the UI / CLI (not the background queue).
    SINGLE_DOWNLOAD = 2
    # The background batch download-queue worker. Acquired PER TRACK (not per
    # batch) so interactive requests interleave between tracks.
    DOWNLOAD_QUEUE = 3
    # Passive/background YouTube metadata, recommendation, search, radio-mix
    # and thumbnail/artwork fetching. Lowest tier: never delays a download or
    # an interactive action, and yields to all of them.
    BACKGROUND_FETCH = 4


# Human-readable names for API/UI surfaces (``describe()`` legend + labels).
PRIORITY_NAMES: dict[int, str] = {
    int(Priority.INTERACTIVE): "interactive",
    int(Priority.SINGLE_DOWNLOAD): "single-download",
    int(Priority.DOWNLOAD_QUEUE): "download-queue",
    int(Priority.BACKGROUND_FETCH): "background-fetch",
}

# What each tier is for (surfaced by ``describe()["legend"]`` and /api/scheduler).
PRIORITY_DESCRIPTIONS: dict[int, str] = {
    int(Priority.INTERACTIVE):
        "user-triggered graph actions (node expand, root lookup / paste URL)",
    int(Priority.SINGLE_DOWNLOAD):
        "immediate single-track downloads triggered directly by the user",
    int(Priority.DOWNLOAD_QUEUE):
        "background batch download-queue worker tracks (one slot per track)",
    int(Priority.BACKGROUND_FETCH):
        "passive metadata / recommendation / search / artwork fetching",
}


# --------------------------------------------------------------------------- #
# wait-timeout configuration
# --------------------------------------------------------------------------- #
# The single config key this gate reads for how long a waiter may queue.
CFG_WAIT_KEY = "scheduler_max_wait_seconds"
# Default max time a task may wait in the priority queue before giving up.
# Generous on purpose: an Expand must wait out ONE active track download
# (pacing + media fetch, typically << 90s) before it can run.
DEFAULT_MAX_WAIT_S = 300.0
# Hard ceiling for the configured wait (config can't stall requests for hours).
MAX_WAIT_CEILING_S = 3600.0


def _wait_timeout(cfg: dict | None, timeout: float | None) -> float:
    """Effective max queue-wait: explicit arg > config > default, clamped.

    ``0`` is legal (fail immediately when busy); negatives clamp to ``0``.
    """
    if timeout is not None:
        raw = float(timeout)
    else:
        raw = DEFAULT_MAX_WAIT_S
        if cfg:
            try:
                raw = float(cfg.get(CFG_WAIT_KEY, DEFAULT_MAX_WAIT_S))
            except (TypeError, ValueError):
                logger.warning("invalid %s value %r; using default %.0fs",
                               CFG_WAIT_KEY, cfg.get(CFG_WAIT_KEY),
                               DEFAULT_MAX_WAIT_S)
    return max(0.0, min(raw, MAX_WAIT_CEILING_S))


class SchedulerTimeout(RuntimeError):
    """A task waited longer than ``scheduler_max_wait_seconds`` in the queue.

    The HTTP layer maps this to 503 so callers see "scheduler busy, retry"
    instead of a hang. The scheduler state stays consistent (the waiter is
    removed before the error is raised).
    """


# --------------------------------------------------------------------------- #
# internals
# --------------------------------------------------------------------------- #
class _Waiter:
    """One queued task (priority + arrival order + label for observability)."""

    __slots__ = ("priority", "seq", "label", "enqueued")

    def __init__(self, priority: int, seq: int, label: str):
        self.priority = priority
        self.seq = seq
        self.label = label
        self.enqueued = time.monotonic()

    @property
    def key(self) -> tuple[int, int]:
        """Sort key: priority first (lower wins), then FIFO arrival order."""
        return (self.priority, self.seq)


class _Active:
    """Descriptor of the task currently holding the execution slot."""

    __slots__ = ("priority", "label", "seq", "started")

    def __init__(self, priority: int, label: str, seq: int):
        self.priority = priority
        self.label = label
        self.seq = seq
        self.started = time.monotonic()

    def describe(self) -> dict:
        return {
            "priority": self.priority,
            "priority_name": PRIORITY_NAMES.get(self.priority,
                                                str(self.priority)),
            "label": self.label,
            "seconds": round(time.monotonic() - self.started, 2),
        }


class _SlotToken:
    """Handle returned by a real (non-nested) :meth:`RequestGate.acquire`."""

    __slots__ = ()


class _NestedToken:
    """Handle for a re-entrant acquire: keeps the OUTER slot, no queueing."""

    __slots__ = ()


class RequestGate:
    """The single-concurrency, priority-ordered execution gate.

    One instance per process (``gate`` below). All state is guarded by one
    :class:`threading.Condition`; waiters poll it with a small quantum so
    deadlines are honored even under missed notifications.
    """

    # Wake-up quantum while waiting (seconds): bounds how late a timeout can
    # fire and protects against a missed notify in exotic corner cases.
    WAIT_QUANTUM_S = 0.2

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._active: Optional[_Active] = None
        self._waiters: list[_Waiter] = []
        self._seq = itertools.count(1)
        # Re-entrancy: how many slot acquisitions the CURRENT thread holds.
        self._tls = threading.local()
        # Observability counters (process lifetime).
        self._granted = 0
        self._total_waited = 0.0
        self._max_waited = 0.0

    # -- re-entrancy ---------------------------------------------------------
    def _depth(self) -> int:
        return getattr(self._tls, "depth", 0)

    # -- queue helpers (call with self._cond held) ----------------------------
    def _head(self) -> Optional[_Waiter]:
        """The waiter that would run next (lowest priority, then FIFO)."""
        if not self._waiters:
            return None
        return min(self._waiters, key=lambda w: w.key)

    # -- acquisition ----------------------------------------------------------
    def acquire(self, priority: int, label: str, *, cfg: dict | None = None,
                timeout: float | None = None) -> "_SlotToken | _NestedToken":
        """Take the execution slot (blocking, priority-ordered).

        Re-entrant: when the calling thread already holds a slot this returns
        immediately (nested no-op) instead of deadlocking on itself.
        Raises :class:`SchedulerTimeout` when the queue wait exceeds the
        effective timeout; the waiter is always removed before raising.
        """
        if self._depth() > 0:
            # Nested acquisition from the slot holder: keep the outer slot.
            self._tls.depth += 1
            return _NestedToken()

        # Validates the tier (Priority(7) raises) and accepts both the enum
        # and a raw int.
        pri = int(Priority(priority))
        waiter = _Waiter(pri, next(self._seq), str(label or "task"))
        deadline = time.monotonic() + _wait_timeout(cfg, timeout)

        with self._cond:
            self._waiters.append(waiter)
            try:
                while True:
                    if self._active is None and self._head() is waiter:
                        self._waiters.remove(waiter)
                        self._active = _Active(pri, waiter.label, waiter.seq)
                        self._granted += 1
                        waited = time.monotonic() - waiter.enqueued
                        self._total_waited += waited
                        self._max_waited = max(self._max_waited, waited)
                        self._tls.depth = 1
                        return _SlotToken()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._waiters.remove(waiter)
                        self._cond.notify_all()
                        raise SchedulerTimeout(_timeout_message(
                            waiter.label, pri, self._active))
                    self._cond.wait(min(remaining, self.WAIT_QUANTUM_S))
            except BaseException:
                # Any error path (timeout included) must leave the queue clean.
                if waiter in self._waiters:
                    self._waiters.remove(waiter)
                    self._cond.notify_all()
                raise

    def release(self, token: "_SlotToken | _NestedToken") -> None:
        """Give the slot back and wake every waiter (highest priority wins).

        Always called from a ``finally`` (see :meth:`slot` / :meth:`run`), so
        a failed or errored task can never wedge the scheduler.
        """
        if isinstance(token, _NestedToken):
            self._tls.depth = max(0, self._depth() - 1)
            return
        self._tls.depth = 0
        with self._cond:
            self._active = None
            self._cond.notify_all()

    # -- describe (observability) ---------------------------------------------
    def has_higher_priority_waiters(self, priority: int) -> bool:
        """True when any queued waiter outranks ``priority``.

        The download-queue worker polls this before claiming its next track:
        if an interactive request (or a direct download) is already waiting in
        the queue, the worker does not claim — it lets that task take the slot
        first, then resumes claiming on a later tick. This turns the
        "Expand between two queue tracks" interleaving into a deterministic
        handshake instead of a race.
        """
        pri = int(Priority(priority))
        with self._cond:
            return any(w.priority < pri for w in self._waiters)

    def describe(self) -> dict:
        """Thread-safe snapshot for /api/scheduler and the queue panel."""
        with self._cond:
            active = self._active.describe() if self._active else None
            waiting = [
                {"priority": w.priority,
                 "priority_name": PRIORITY_NAMES.get(w.priority,
                                                     str(w.priority)),
                 "label": w.label}
                for w in sorted(self._waiters, key=lambda w: w.key)
            ]
            granted = self._granted
            total_waited = self._total_waited
            max_waited = self._max_waited
        return {
            "active": active,
            "waiting": waiting,
            "waiting_count": len(waiting),
            "granted": granted,
            "total_waited_seconds": round(total_waited, 2),
            "max_waited_seconds": round(max_waited, 2),
            "legend": _legend(),
        }

    def reset_for_tests(self) -> None:
        """TEST-ONLY: force the gate empty (a leaked slot must not poison the
        next test). Never call from production code."""
        with self._cond:
            self._active = None
            self._waiters.clear()
            self._granted = 0
            self._total_waited = 0.0
            self._max_waited = 0.0
            self._cond.notify_all()
        self._tls.depth = 0


def _timeout_message(label: str, priority: int,
                     active: Optional[_Active]) -> str:
    """Why a scheduler wait gave up (surfaced verbatim via HTTP 503)."""
    if active is not None:
        behind = (f"behind active task '{active.label}' "
                  f"({PRIORITY_NAMES.get(active.priority, active.priority)})")
    else:
        behind = "behind higher-priority queued tasks"
    return (f"scheduler wait timed out for '{label}' "
            f"(priority {PRIORITY_NAMES.get(priority, priority)}): "
            f"{behind}")


def _legend() -> dict[str, dict[str, str]]:
    """Priority tier legend (for /api/scheduler and the frontend)."""
    return {
        str(int(p)): {"name": PRIORITY_NAMES[int(p)],
                      "description": PRIORITY_DESCRIPTIONS[int(p)]}
        for p in sorted(Priority)
    }


# --------------------------------------------------------------------------- #
# module-level single gate + the only API call sites should use
# --------------------------------------------------------------------------- #
gate = RequestGate()


@contextmanager
def slot(priority: "Priority | int", label: str, *, cfg: dict | None = None,
         timeout: float | None = None):
    """Context manager holding the execution slot (release guaranteed).

    Usage::

        with scheduler.slot(scheduler.Priority.DOWNLOAD_QUEUE, "queue track"):
            do_the_download()
    """
    token = gate.acquire(priority, label, cfg=cfg, timeout=timeout)
    try:
        yield token
    finally:
        gate.release(token)


def run(priority: "Priority | int", label: str, fn: Callable[..., Any],
        *args, cfg: dict | None = None, timeout: float | None = None,
        **kwargs) -> Any:
    """Run ``fn(*args, **kwargs)`` while holding one scheduler slot.

    The slot is released in a ``finally`` even when ``fn`` raises, so a failed
    task never deadlocks the scheduler; the exception propagates to the caller
    unchanged. Returns ``fn``'s return value.
    """
    with slot(priority, label, cfg=cfg, timeout=timeout):
        return fn(*args, **kwargs)


def describe() -> dict:
    """Snapshot of the gate: active task, waiters, counters, tier legend."""
    return gate.describe()


def has_higher_priority_waiters(priority: "Priority | int") -> bool:
    """True when a queued task outranks ``priority`` (queue-worker yield check)."""
    return gate.has_higher_priority_waiters(priority)


def reset_for_tests() -> None:
    """TEST-ONLY pass-through to :meth:`RequestGate.reset_for_tests`."""
    gate.reset_for_tests()
