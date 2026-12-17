"""Terminal UI helpers: colors, ASCII main screen, download progress + reports.

Rich/color output is only enabled on an interactive terminal (or when a TTY is
attached and NO_COLOR is not set). Non-TTY callers (LLM agents, pipes) get the
same information with plain text and no ANSI.
"""
from __future__ import annotations

import os
import sys


def init_console() -> None:
    """Best-effort UTF-8 + ANSI console setup (mostly for Windows).

    The banner and the progress bar use Unicode block/Braille glyphs. Legacy
    Windows consoles default to a non-UTF-8 code page, which turns a simple
    ``print`` into ``UnicodeEncodeError`` — reconfigure the streams (and enable
    virtual-terminal processing so the ANSI colors render) before any output.
    A no-op everywhere it does not apply, and never fatal.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - older/odd streams
            pass
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            for handle_id in (-11, -12):          # STD_OUTPUT / STD_ERROR
                handle = kernel32.GetStdHandle(handle_id)
                mode = ctypes.c_uint32()
                if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                    # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
                    kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:  # noqa: BLE001 - no console / restricted env
            pass


BANNER = """\
⣿⣿⣿⣿⣿⣷⣿⣿⣿⡅⡹⢿⠆⠙⠋⠉⠻⠿⣿⣿⣿⣿⣿⣿⣮⠻⣦⡙⢷⡑⠘⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⣌⠡⠌⠂⣙⠻⣛⠻⠷⠐⠈⠛⢱⣮⣷⣽⣿
⣿⣿⣿⣿⡇⢿⢹⣿⣶⠐⠁⠀⣀⣠⣤⠄⠀⠀⠈⠙⠻⣿⣿⣿⣦⣵⣌⠻⣷⢝⠦⠚⢿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⢟⣻⣿⣊⡃⠀⣙⠿⣿⣿⣿⣎⢮⡀⢮⣽⣿⣿
⢿⣿⣿⣿⣧⡸⡎⡛⡩⠖⠀⣴⣿⣿⣿⠀⠀⠀⠀⠸⠇⠀⠙⢿⣿⣿⣿⣷⣌⢷⣑⢷⣄⠻⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⡿⣫⠶⠛⠉⠀⠁⠀⠈⠈⠀⠠⠜⠻⣿⣆⢿⣼⣿⣿⣿
⢐⣿⣿⣿⣿⣧⢧⣧⢻⣦⢀⣹⣿⣿⣿⣇⠀⠄⠀⠀⠀⡀⠀⠈⢻⣿⣿⣿⣿⣷⣝⢦⡹⠷⡙⢿⣿⣿⣿⣿⣿⣿⣿⣿⠈⠁⠀⠀⠀⠁⠀⠀⠀⠱⣶⣄⡀⠀⠈⠛⠜⣿⣿⣿⣿
⠀⠊⢫⣿⣏⣿⡌⣼⣄⢫⡌⣿⣿⣿⣿⣿⣦⡈⠲⣄⣤⣤⡡⢀⣠⣿⣿⣿⣿⣿⣿⣷⣼⣍⢬⣦⡙⣿⣿⣿⣿⣿⣯⢁⡄⠀⡀⡀⠀⠄⢈⣠⢪⠀⣿⣿⣿⣦⠀⢉⢂⠹⡿⣿⣿
⠀⠀⠄⢹⢃⢻⣟⠙⣿⣦⠱⢻⣿⣿⣿⣿⣿⣿⣷⣬⣍⣭⣥⣾⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣶⡙⢿⣼⡿⣿⣿⣿⣿⣿⣷⣄⠘⣱⢦⣤⡴⡿⢈⣼⣿⣿⣿⣇⣴⣶⣮⣅⢻⣿⡏
⠀⠀⠈⠹⣇⢡⢿⡆⠻⣿⣷⠀⢻⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⣍⡻⣿⣟⣻⣿⣿⣿⣿⣷⣦⣥⣬⣤⣴⣾⣿⣿⣿⣿⣷⣿⣿⣿⣿⣷⡜⠃
⠀⠀⠀⢀⣘⠈⢂⠃⣧⡹⣿⣷⡄⠙⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣮⣅⡙⢿⣟⠿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⠋⡕⠂
⠀⠀⠀⠀⠀⠀⠛⢷⣜⢷⡌⠻⣿⣿⣦⣝⣻⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣯⣹⣷⣦⣹⢿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⠿⠉⠃⠀"""

TAGLINE = "fyp2mp3 — YouTube music downloader + recommender for LLM agents"

DESCRIPTION = (
    "Batch-download YouTube music as MP3 with embedded metadata, dodge bot\n"
    "protection (browser cookies + proxy + player clients), find similar tracks,\n"
    "and grow a local library outward. CLI-first, JSON-ready for LLM agents."
)

COMMANDS = [
    ("download URL...",     "Download to MP3; embeds id/url/title/artist metadata"),
    ("download --from-json JSON", "Download published find/expand candidates"),
    ("find URL|ID...",      "Recommend similar music from seed links (YouTube radio)"),
    ("expand -d DIR",       "Grow a folder from its own embedded track IDs"),
    ("retag FILE|DIR",      "Backfill metadata on MP3s that lack it"),
    ("split FILE --equal N | --max-count N", "Split a candidates JSON into numbered files"),
    ("inspect FILE|DIR",    "Read back embedded metadata from MP3s"),
    ("search QUERY",        "Free-text YouTube search"),
    ("config",              "Print effective configuration / dump an example"),
    ("update",              "Upgrade yt-dlp and sync the pinned version"),
    ("version",             "Print version"),
]

EXIT_CODES = [
    ("0",   "success"),
    ("1",   "no-op / bad input"),
    ("2",   "one or more downloads failed"),
    ("130", "interrupted"),
]


# Set by the CLI from config ``ux``. When False, all rich UI (banner, colors,
# per-file progress, fancy report) is suppressed for minimal LLM output.
ENABLED = True


def enabled() -> bool:
    return ENABLED


def _is_tty(stream) -> bool:
    try:
        return bool(stream.isatty())
    except Exception:
        return False


class Progress:
    """The one, atomic live progress bar used by every counting call.

    Renders ``  [label] [████░░░░] done/total  message`` in place (carriage
    return). It's a strict no-op when ``ui`` is disabled or the target stream
    is not a TTY, so non-interactive / LLM callers get no ANSI churn — the same
    information is still printed by the caller's plain-text report.

    Use it as a context manager so the line is always finalized with a newline::

        with ui.Progress(total, label="retag") as bar:
            for i, f in enumerate(files, 1):
                bar.update(i, f)
                ...
    """

    def __init__(self, total, *, label="", bar_width=20, out=None):
        self.total = max(int(total or 0), 1)
        self.label = label
        self.bar_width = bar_width
        self.out = out or sys.stderr
        self._active = enabled() and _is_tty(self.out)
        self._closed = False
        self._last_len = 0
        self._count = 0
        self._pct = 0.0

    def _render(self, left, right) -> None:
        n = int(self._pct / 100.0 * self.bar_width)
        bar = "\u2588" * n + "\u2591" * (self.bar_width - n)
        line = f"  {self.label}[{bar}] {left}"
        if right:
            line += f"  {right}"
        pad = max(0, self._last_len - len(line))
        self.out.write("\r" + line + " " + pad * " ")
        self.out.flush()
        self._last_len = len(line)

    def update(self, done, message="") -> None:
        """Set absolute count progress ``done`` (1-based) and re-render."""
        if not self._active or self._closed:
            return
        self._count = min(int(done), self.total)
        self._pct = self._count / self.total * 100.0
        self._render(f"{self._count}/{self.total}", message)

    def update_pct(self, pct, message="") -> None:
        """Set progress by a 0-100 percentage (used by the byte download bar)."""
        if not self._active or self._closed:
            return
        self._pct = min(max(float(pct), 0.0), 100.0)
        self._render(f"{self._pct:5.1f}%", message)

    def close(self) -> None:
        if self._active and not self._closed:
            self.out.write("\n")
            self.out.flush()
        self._closed = True

    def __enter__(self) -> "Progress":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False


def lazy_progress(label: str, out=None):
    """Return ``(callback, close)`` driving one lazily-created Progress bar.

    ``callback(idx, total, message="")`` builds the bar with the first ``total``
    it sees (so the total only needs to be known when the first item runs) and
    re-renders; ``close()`` finalizes the line. The one progress trampoline
    shared by ``find``, ``expand`` and any future batch command, instead of each
    duplicating the same bar-or-None closure.
    """
    bar = None

    def callback(idx: int, total: int, message: str = "") -> None:
        nonlocal bar
        if bar is None:
            bar = Progress(total, label=label, out=out or sys.stderr)
        bar.update(idx + 1, message)

    def close() -> None:
        if bar is not None:
            bar.close()

    return callback, close


def use_color(stream=None) -> bool:
    stream = stream or sys.stdout
    if not ENABLED:
        return False
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def paint(stream, text: str, code: str) -> str:
    if not use_color(stream):
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


# --- convenience colorizers (target a stream) -----------------------------
def green(stream, t): return paint(stream, t, "32")
def red(stream, t): return paint(stream, t, "31")
def yellow(stream, t): return paint(stream, t, "33")
def cyan(stream, t): return paint(stream, t, "36")
def bold(stream, t): return paint(stream, t, "1")
def dim(stream, t): return paint(stream, t, "2")
def success(stream, t): return paint(stream, t, "1;32")   # bold green
def fail(stream, t): return paint(stream, t, "1;31")      # bold red
def muted(stream, t): return paint(stream, t, "90")       # bright black


def show_banner(stream=None) -> None:
    stream = stream or sys.stderr
    banner = "\n".join(f"  {ln}" for ln in BANNER.splitlines())
    try:
        stream.write(banner + "\n\n")
    except UnicodeEncodeError:
        # A console that still cannot encode the glyphs: skip the art rather
        # than crash the command.
        stream.write("  fyp2mp3\n\n")


def show_main_screen(stream=None) -> None:
    """ASCII main screen: banner + program description + command help."""
    stream = stream or sys.stderr
    show_banner(stream)
    stream.write(bold(stream, TAGLINE) + "\n\n")
    stream.write(DESCRIPTION + "\n\n")
    stream.write(bold(stream, "Commands") + "\n")
    for usage, blurb in COMMANDS:
        stream.write(f"  {cyan(stream, usage):<26} {blurb}\n")
    stream.write("\n" + bold(stream, "Exit codes") + "\n")
    for code, meaning in EXIT_CODES:
        stream.write(f"  {yellow(stream, code):<5} {meaning}\n")
    stream.write("\nAll commands accept --json for machine-readable (LLM) output.\n")
    stream.write(dim(stream, "Use fyp2mp3 <command> --help for per-command options.\n"))
    stream.write("\n")


def print_fancy_report(results, stream=None, attempts=None) -> None:
    """Final download report: successes green with paths, failures red + reason.

    ``attempts`` (optional) is a list aligned with ``results`` giving how many
    tries each item took, so items that only succeeded after a retry are marked.

    Minimal plain (one-line-per-item) report when ENABLED is False.
    """
    stream = stream or sys.stdout
    attempts = attempts or [1] * len(results)
    ok = [r for r in results if r.okay]
    skipped = [r for r in results if not r.okay and r.skipped]
    bad = [r for r in results if not r.okay and not r.skipped]

    if not ENABLED:
        stream.write(f"Downloaded: {len(ok)}/{len(results)}\n")
        for r in results:
            status = "OK" if r.okay else ("SKIP" if r.skipped else "FAIL")
            dest = r.files[0] if r.okay and r.files else r.error or "?"
            stream.write(f"  {status}  {_resolved_name(r)}\n")
            stream.write(f"      -> {dest}\n")
        stream.write("\n")
        return

    stream.write("\n" + "=" * 64 + "\n")
    stream.write(f"  {bold(stream, 'DOWNLOAD REPORT')}\n")
    stream.write("=" * 64 + "\n\n")

    if ok:
        stream.write(f"  {success(stream, 'SUCCESS')}  ({cyan(stream, str(len(ok)))})  ")
        stream.write(muted(stream, "downloaded:"))
        stream.write("\n")
        for i, r in enumerate(results):
            if not r.okay:
                continue
            name = _resolved_name(r)
            dest = r.files[0] if r.files else "?"
            tag = " OK" if attempts[i] == 1 else f" OK (retry {attempts[i]})"
            stream.write(f"    {green(stream, chr(0x2714) + tag)}  {name}\n")
            stream.write(f"          {muted(stream, dest)}\n")
        stream.write("\n")
    if skipped:
        stream.write(f"  {yellow(stream, 'SKIPPED')}  ({cyan(stream, str(len(skipped)))})  ")
        stream.write(muted(stream, "unavailable (not retried):"))
        stream.write("\n")
        for r in skipped:
            stream.write(f"    {yellow(stream, chr(0x2295) + ' SKIP')}  {_resolved_name(r)}\n")
            stream.write(f"          {muted(stream, str(r.error))}\n")
        stream.write("\n")
    if bad:
        stream.write(f"  {fail(stream, 'FAILED')}  ({cyan(stream, str(len(bad)))})  ")
        stream.write(muted(stream, "with errors:"))
        stream.write("\n")
        for i, r in enumerate(results):
            if r.okay or r.skipped:
                continue
            name = _resolved_name(r)
            tag = " FAIL" if attempts[i] == 1 else f" FAIL (try {attempts[i]})"
            stream.write(f"    {red(stream, chr(0x2718) + tag)}  {name}\n")
            stream.write(f"          {muted(stream, str(r.error))}\n")
        stream.write("\n")

    total = len(results)
    rate = (len(ok) / total * 100) if total else 0
    summary = f"  {len(ok)}/{total} succeeded ({rate:.0f}%)"
    if skipped:
        summary += f"  —  {len(skipped)} skipped (unavailable)"
    if bad:
        summary += f"  —  {len(bad)} failed"
    stream.write("-" * 64 + "\n")
    stream.write(("  " + success(stream, summary)) if not bad
                 else ("  " + fail(stream, summary)))
    if bad:
        stream.write(yellow(stream, "\n  Tip: rerun the failed items, or check "
                                    "the anti-bot config (cookies/proxy)."))
        stream.write("\n")
    stream.write("\n")


def _resolved_name(r) -> str:
    info = r.info or {}
    return " - ".join(
        x for x in (str(info.get("title") or ""), str(r.url)) if x
    ) or r.url
