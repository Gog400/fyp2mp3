"""Pytest configuration + a test-report plugin for the fyp2mp3 suite.

Makes the project importable from the repo root, and after every run writes a
Markdown report documenting which test cases passed and which failed, so an
agent can immediately identify a failure.

Features
--------
* **Stable case metadata.** Each test is tagged with the shared
  ``case(case_id, description, *tags)`` helper (from ``steps.py``). The plugin
  reads ``__case_id__`` / ``__case_desc__`` / ``__case_tags__`` back.
* **Latest + timestamped reports.** A "latest" report is always written to
  ``--report-path`` (default ``tests/reports/test_report.md``), and timestamped
  copies are kept under ``--report-dir`` (default ``tests/reports/``) so run
  history is preserved.
* **Per-test durations.** Every test's wall-clock time lands in the report's
  ``Duration`` column and the ``Wall time`` header line.
* **Live on-screen progress.** When run in a real terminal, a live reporter
  lists the tests, shows the currently running test with a ticking timer and
  prints each finished test with its duration, then a summary with the slowest
  tests. Auto-enabled on a TTY; ``--no-live`` disables it, ``--live`` forces it.
* **Customise with CLI flags.** ``--report-path PATH``, ``--report-dir DIR``
  and ``--no-report`` are accepted by the test runner (also via ``run_tests.sh``).
* **Inline failure tracebacks.** The ``## Failures`` section includes the
  captured traceback / assertion text for every failed case.

Run everything and get a report with::

    ./run_tests.sh
"""
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "src"))
sys.path.insert(0, _ROOT)

REPORT_PATH_DEFAULT = "tests/reports/test_report.md"
REPORT_DIR_DEFAULT = "tests/reports"

# Small helpers for the live on-screen test runner (see _LiveReporter below).
_ANSI = {"reset": "\x1b[0m", "dim": "\x1b[2m", "red": "\x1b[31m",
         "green": "\x1b[32m", "yellow": "\x1b[33m", "cyan": "\x1b[36m",
         "bold": "\x1b[1m"}


def pytest_addoption(parser):
    group = parser.getgroup("test-report", "fyp2mp3 test report")
    group.addoption(
        "--report-path",
        default=None,
        metavar="PATH",
        help="where to write the 'latest' report (default: tests/reports/test_report.md)",
    )
    group.addoption(
        "--report-dir",
        default=None,
        metavar="DIR",
        help="directory for timestamped report copies (default: tests/reports/)",
    )
    group.addoption(
        "--no-report",
        action="store_true",
        help="skip writing the markdown report entirely",
    )
    group.addoption(
        "--live",
        action="store_true",
        default=None,
        help="force the live on-screen test progress (default: auto-enable when stdout is a terminal)",
    )
    group.addoption(
        "--no-live",
        action="store_true",
        help="disable the live on-screen test progress entirely",
    )


# nodeid -> {"id", "desc", "tags", "outcome", "name"}
_CASES: dict = {}
# nodeid -> outcome
_OUTCOMES: dict = {}
# nodeid -> traceback text (for FAILED cases)
_FAILURES: dict = {}
# nodeid -> wall-clock seconds the test took (setup + call + teardown)
_DURATIONS: dict = {}


def pytest_collection_modifyitems(config, items):
    """Snapshot case metadata for every collected test, keyed by nodeid."""
    for item in items:
        func = getattr(item, "obj", None)
        case_id = getattr(func, "__case_id__", None)
        desc = getattr(func, "__case_desc__", "")
        tags = getattr(func, "__case_tags__", ())
        _CASES[item.nodeid] = {
            "id": case_id or item.name,
            "desc": desc,
            "tags": tags,
            "name": item.name,
            "outcome": "UNKNOWN",
        }
        _OUTCOMES[item.nodeid] = None
        _FAILURES[item.nodeid] = None
        _DURATIONS[item.nodeid] = None


def pytest_runtest_logreport(report):
    """Record each test's overall outcome and keep failure tracebacks."""
    nodeid = report.nodeid
    if nodeid not in _OUTCOMES:
        _OUTCOMES[nodeid] = None
    if report.failed:
        _OUTCOMES[nodeid] = "FAILED"
        _FAILURES[nodeid] = getattr(report, "longreprtext", None) or str(report.longrepr)
    elif report.skipped and _OUTCOMES[nodeid] != "FAILED":
        _OUTCOMES[nodeid] = _OUTCOMES[nodeid] or "SKIPPED"
    elif report.when == "call" and report.passed:
        _OUTCOMES[nodeid] = _OUTCOMES[nodeid] or "PASSED"
    # Keep the call-phase duration (setup has its own shorter report).
    if report.when == "call":
        _DURATIONS[nodeid] = max(report.duration or 0.0, 0.0)
    elif report.when == "setup" and (report.failed or report.skipped):
        _DURATIONS[nodeid] = max(report.duration or 0.0, 0.0)


def pytest_sessionfinish(session, exitstatus):
    if session.config.getoption("no_report"):
        return
    results = [
        (nodeid, meta, _OUTCOMES.get(nodeid) or "UNKNOWN")
        for nodeid, meta in _CASES.items()
    ]
    if not results:
        return

    report_path = session.config.getoption("report_path")
    if report_path:
        report_path = Path(report_path)
        # Resolve relative to the run's working directory (repo root).
        if not report_path.is_absolute():
            report_path = Path(os.getcwd()) / report_path
    else:
        report_path = _repo() / REPORT_PATH_DEFAULT

    report_dir = session.config.getoption("report_dir")
    report_dir = Path(report_dir) if report_dir else _repo() / REPORT_DIR_DEFAULT

    timestamp = _now()
    stamp = timestamp.replace(":", "").replace(" ", "_")  # 2026-12-12_003319

    written = []
    latest = _render(results)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(latest, encoding="utf-8")
    written.append(report_path)

    # Keep a timestamped copy for run history (unless identical path already hit).
    report_dir.mkdir(parents=True, exist_ok=True)
    hist = report_dir / f"{report_path.stem}_{stamp}.md"
    if hist.resolve() != report_path.resolve():
        hist.write_text(latest, encoding="utf-8")
        written.append(hist)

    _print_summary(results, written)


def _fmt_dur(seconds) -> str:
    """Format a duration for humans: 0.42s, 12.3s, 1m 04.2s, 2h 05m."""
    if seconds is None:
        return "-"
    total = float(seconds)
    if total < 60:
        return f"{total:.2f}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{int(minutes)}m {secs:04.1f}s"
    hours, minutes = divmod(int(minutes), 60)
    return f"{hours}h {minutes:02d}m"


def _render(results) -> str:
    total_wall = sum(float(_DURATIONS.get(n) or 0.0) for n, _, _ in results)
    lines = [
        "# fyp2mp3 Test Report",
        "",
        f"- Generated: {_now()}",
        f"- Total: {len(results)}",
        f"- Wall time: {_fmt_dur(total_wall)}",
        "",
        "| Status | Case ID | Test | Duration | Tags | Description |",
        "| ------ | ------- | ---- | -------- | ---- | ----------- |",
    ]
    ordered = sorted(results, key=lambda r: (r[1]["id"], r[0]))
    for nodeid, meta, outcome in ordered:
        tags = ", ".join(meta["tags"]) or "-"
        safe = meta["desc"].replace("|", "\\|").replace("\n", " ").strip()
        lines.append(
            f"| {outcome} | {meta['id']} | {meta['name']} | {_fmt_dur(_DURATIONS.get(nodeid))} "
            f"| {tags} | {safe} |"
        )

    # Failure summary with inline tracebacks for fast agent triage.
    lines += ["", "## Failures", ""]
    failed = [(r[0], r[1]) for r in ordered if r[2] == "FAILED"]
    if not failed:
        lines.append("No failures.")
    else:
        for nodeid, meta in failed:
            lines.append(f"- **{meta['id']}** (`{meta['name']}`): {meta['desc']}")
            tb = _FAILURES.get(nodeid)
            if tb:
                indented = "\n".join("    " + ln if ln else ln
                                     for ln in str(tb).splitlines())
                lines.append("  ```")
                lines.append(indented)
                lines.append("  ```")
                lines.append("")
    return "\n".join(lines) + "\n"


def _print_summary(results, written) -> None:
    counts = {}
    for _, meta, outcome in results:
        counts[outcome] = counts.get(outcome, 0) + 1
    summary = "PASSED=%d FAILED=%d SKIPPED=%d UNKNOWN=%d" % (
        counts.get("PASSED", 0),
        counts.get("FAILED", 0),
        counts.get("SKIPPED", 0),
        counts.get("UNKNOWN", 0),
    )
    print(f"\n# TEST REPORT: {summary}", file=sys.stderr)
    for path in written:
        print(f"# report written to {path}", file=sys.stderr)


def _repo() -> Path:
    return Path(__file__).resolve().parent.parent


def _now() -> str:
    import datetime

    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------- #
# live on-screen progress
# --------------------------------------------------------------------------- #
class _LiveReporter:
    """Prints a test plan header, the currently running test with a ticking
    timer, one status line per finished test (with its duration) and a final
    summary. Auto-enabled when stderr is a terminal; disable with --no-live.
    """

    def __init__(self, config):
        forced = config.getoption("live")
        disabled = config.getoption("no_live")
        tty = sys.stderr.isatty() and sys.stdout.isatty()
        self.enabled = (not disabled) and (forced or tty)
        self.ansi = self.enabled and tty
        self.plan = []            # per-test plan entries, in run order
        self.per_file = {}        # test file -> count
        self.current = None       # nodeid of the test running right now
        self._started = 0.0       # time the current test began
        self._done = 0
        self._stop = False
        self._lock = threading.Lock()
        self._ticker = None
        self._start_wall = time.time()

    # -- hooks --------------------------------------------------------------
    def pytest_collection_modifyitems(self, config, items):
        for i, item in enumerate(items, start=1):
            func = getattr(item, "obj", None)
            case_id = getattr(func, "__case_id__", None) or item.name
            desc = getattr(func, "__case_desc__", "") or ""
            self.plan.append({
                "nodeid": item.nodeid,
                "num": i,
                "id": case_id,
                "desc": desc,
                "name": item.name,
            })
            self.per_file[item.nodeid.split("::")[0]] = \
                self.per_file.get(item.nodeid.split("::")[0], 0) + 1
        if self.enabled:
            self._header(len(items))
            if self.ansi:
                self._ticker = threading.Thread(target=self._tick, daemon=True)
                self._ticker.start()

    def pytest_runtest_logstart(self, nodeid, location):
        if not self.enabled:
            return
        with self._lock:
            self.current = nodeid
            self._started = time.time()
        if self.ansi:
            self._write("\n" + self._running_line(), newline=False)

    def pytest_runtest_logreport(self, report):
        if not self.enabled:
            return
        if report.nodeid != self.current:
            return
        # Finalize on the call report, or on a setup failure/skip.
        if report.when == "call" or (report.when == "setup" and
                                     (report.failed or report.skipped)):
            self._finish(report)

    # -- rendering -----------------------------------------------------------
    @property
    def _total(self):
        return len(self.plan)

    def _header(self, total):
        parts = []
        for f, n in sorted(self.per_file.items()):
            parts.append(f"{f}·{n}")
        big = "  ".join(parts)
        w = _term_width()
        bar = "─" * max(10, w - 1)
        if self.ansi:
            self._write(f"\x1b[1m\x1b[36m── fyp2mp3: {total} tests ──{bar}\x1b[0m"
                        f"\n  \x1b[2m{big}\x1b[0m")
        else:
            self._write(f"── fyp2mp3: {total} tests ──\n  {big}")

    def _running_line(self):
        nodeid = self.current
        entry = self._plan(nodeid)
        if not entry:
            return ""
        elapsed = time.time() - self._started
        head = f"[{entry['num']:>3}/{self._total}]"
        tail = f"{entry['id']} — {entry['desc']}".strip(" —")
        if self.ansi:
            color = _ANSI["yellow"]
            reset = _ANSI["reset"]
            return (f"{_ANSI['dim']}{head}{reset} {color}▶ running {reset}"
                    f"{_fmt_dur(elapsed)}  {tail}")
        return f"{head} ▶ running {_fmt_dur(elapsed)}  {tail}"

    def _finish(self, report=None, nodeid=None):
        nodeid = nodeid or (report.nodeid if report is not None else None)
        if nodeid is None:
            return
        with self._lock:
            elapsed = time.time() - self._started
            self._done += 1
            self.current = None
        _DURATIONS[nodeid] = max(elapsed, 0.0)
        entry = self._plan(nodeid)
        if not entry:
            return
        if report is None:
            out = _OUTCOMES.get(nodeid) or "UNKNOWN"
        elif report.failed:
            out = "FAILED"
        elif report.skipped:
            out = "SKIPPED"
        else:
            out = "PASSED"
        _OUTCOMES[nodeid] = out
        mark, color = {"PASSED": ("✓", _ANSI["green"]),
                       "FAILED": ("✗", _ANSI["red"]),
                       "SKIPPED": ("⊘", _ANSI["yellow"])}.get(
                           out, ("?", _ANSI["reset"]))
        reset = _ANSI["reset"]
        head = f"[{entry['num']:>3}/{self._total}]"
        tail = f"{entry['id']} — {entry['desc']}".strip(" —")
        if self.ansi:
            line = (f"{_ANSI['dim']}{head}{reset} {color}{mark} {out:<7}{reset}"
                    f"{_ANSI['bold']}{_fmt_dur(elapsed)}{reset}  {tail}")
            self._write("\r" + _pad(line) + "\n")
        else:
            line = f"{head} {mark} {out:<7} {_fmt_dur(elapsed)}  {tail}"
            self._write(line)

    def _plan(self, nodeid):
        for e in self.plan:
            if e["nodeid"] == nodeid:
                return e
        return None

    def _write(self, text, newline=True):
        try:
            sys.stderr.write(text + ("\n" if newline else ""))
            sys.stderr.flush()
        except Exception:
            pass

    def _tick(self):
        while not self._stop:
            time.sleep(0.5)
            with self._lock:
                if self.current is None:
                    continue
            self._write("\r" + _pad(self._running_line()), newline=False)

    # -- summary -------------------------------------------------------------
    def pytest_sessionfinish(self, session, exitstatus):
        self._stop = True
        if self._ticker:
            self._ticker.join(timeout=1.0)
        if self.current is not None:
            self._finish(nodeid=self.current)
        if not self.enabled:
            return
        total = float(time.time() - self._start_wall)
        counts = {"PASSED": 0, "FAILED": 0, "SKIPPED": 0, "UNKNOWN": 0}
        for nodeid, outcome in _OUTCOMES.items():
            counts[outcome or "UNKNOWN"] = counts.get(outcome or "UNKNOWN", 0) + 1
        done = sum(counts.values()) or self._total
        if self.ansi:
            ok = _ANSI["green"] if counts["FAILED"] == 0 else _ANSI["red"]
            summary = (f"{_ANSI['bold']}{_ANSI['cyan']}── fyp2mp3 done"
                       f"{_ANSI['reset']}  {ok}{counts['PASSED']} passed"
                       f"{_ANSI['reset']}  {_ANSI['red']}{counts['FAILED']} failed"
                       f"{_ANSI['reset']}  {_ANSI['yellow']}{counts['SKIPPED']} skipped"
                       f"{_ANSI['reset']}   ({done}/{self._total})  wall"
                       f" {_fmt_dur(total)}  avg {_fmt_dur(total / max(done, 1))}")
        else:
            summary = (f"── fyp2mp3 done  {counts['PASSED']} passed  "
                       f"{counts['FAILED']} failed  {counts['SKIPPED']} skipped  "
                       f"({done}/{self._total})  wall {_fmt_dur(total)}  "
                       f"avg {_fmt_dur(total / max(done, 1))}")
        self._write("\n" + summary)
        slow = self._slowest(5)
        if slow:
            lines = ["  slowest tests:"]
            for nodeid, dur in slow:
                entry = self._plan(nodeid)
                name = entry["id"] if entry else nodeid
                lines.append(f"    {_fmt_dur(dur)}  {name}")
            self._write("\n".join(lines))
        self._write("  per-test durations:  " + str(_repo() /
                    REPORT_PATH_DEFAULT) + "  (--no-live disables this)")

    def _slowest(self, n):
        timed = [(nid, d) for nid, d in _DURATIONS.items() if d is not None]
        return sorted(timed, key=lambda t: t[1], reverse=True)[:n]


def _term_width():
    try:
        return shutil.get_terminal_size(fallback=(100, 24)).columns
    except Exception:
        return 100


def _pad(text, width=None):
    """Right-pad ``text`` to the terminal width so \r rewrites clean old text."""
    w = width or (_term_width() - 1)
    plain_len = text.replace("\r", "")
    # Approximate visible width by stripping ANSI escapes.
    import re
    visible = re.sub(r"\x1b\[[0-9;]*m", "", plain_len)
    pad = max(0, w - len(visible))
    return text + (" " * pad)


def pytest_configure(config):
    """Wire the live reporter in once the options are known."""
    reporter = _LiveReporter(config)
    config.pluginmanager.register(reporter, "fyp2mp3-live-reporter")


def _hermetic_db_path(tmp_path_factory):
    """A per-session temp DB path so tests can never touch the real project DB."""
    import fyp2mp3.db as dbmod

    tmpdir = tmp_path_factory.mktemp("fyp2mp3-test-db")
    return tmpdir / "test.db", dbmod


@pytest.fixture(autouse=True)
def offline_artist_recovery(monkeypatch):
    """Never let artist recovery reach YouTube during the suite.

    The graph routes queue a background recovery pass, and the recovery service
    calls ``finder.fetch_video_metadata`` by default. Stubbing it here keeps
    every test hermetic; the enrichment tests inject their own ``fetch``.
    """
    import fyp2mp3.finder as finder_mod
    monkeypatch.setattr(finder_mod, "fetch_video_metadata",
                        lambda video_id, cfg=None: None)
    yield


@pytest.fixture(autouse=True)
def hermetic_default_db(tmp_path_factory, monkeypatch):
    """Redirect the *default* DB path to a temp file for the whole suite.

    Any code path that reaches the database without an explicit ``db_path`` in
    its config falls back to ``db.default_db_path()`` (the real project DB).
    Patching that default means no offline or e2e test can ever create or mutate
    ``<project_root>/fyp2mp3.db``. Tests that pass their own ``db_path`` (the
    intended pattern) are unaffected.
    """
    path, dbmod = _hermetic_db_path(tmp_path_factory)
    monkeypatch.setattr(dbmod, "default_db_path", lambda: path)
    yield
    # Remove the temp DB (+ WAL/SHM sidecars) so no test data is kept around.
    for suffix in ("", "-wal", "-shm"):
        try:
            Path(str(path) + suffix).unlink(missing_ok=True)
        except OSError:
            pass