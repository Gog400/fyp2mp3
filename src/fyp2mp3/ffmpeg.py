"""FFmpeg discovery (cross-platform).

yt-dlp shells out to ``ffmpeg`` for MP3 extraction and metadata/cover
embedding, and the library's artwork cropper does too. On Linux/macOS a system
install is usual, but a fresh Windows box rarely has one — so besides ``PATH``
we also accept the **bundled** binary from the optional ``imageio-ffmpeg``
package (``pip install fyp2mp3[ffmpeg]``).

Nothing here imports a heavy dependency at module load: the optional package
is probed lazily and a miss simply returns ``None`` (callers fall back to
yt-dlp's own warning).
"""
from __future__ import annotations

import shutil
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _bundled_ffmpeg() -> str | None:
    try:
        import imageio_ffmpeg  # type: ignore
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001 - optional dependency / download miss
        return None
    return exe if exe and Path(exe).exists() else None


@lru_cache(maxsize=1)
def _bundled_ffprobe() -> str | None:
    """imageio-ffmpeg only ships ffmpeg; derive a sibling ffprobe if present."""
    exe = _bundled_ffmpeg()
    if not exe:
        return None
    cand = Path(exe).with_name("ffprobe" + (".exe" if exe.lower().endswith(".exe") else ""))
    return str(cand) if cand.exists() else None


def find_ffmpeg() -> str | None:
    """A usable ``ffmpeg`` path: system ``PATH`` first, then the bundled one."""
    exe = shutil.which("ffmpeg")
    return exe or _bundled_ffmpeg()


def find_ffprobe() -> str | None:
    """A usable ``ffprobe`` path (system ``PATH``, then a bundled sibling)."""
    exe = shutil.which("ffprobe")
    return exe or _bundled_ffprobe()


def ffmpeg_location() -> str | None:
    """Value for yt-dlp's ``ffmpeg_location`` (binary path or directory)."""
    return find_ffmpeg()


def ffmpeg_missing_help() -> str:
    """A short, OS-aware install hint for the 'ffmpeg is missing' case."""
    import sys
    if sys.platform.startswith("win"):
        return ("Install it with:  winget install Gyan.FFmpeg   (or "
                "choco install ffmpeg), then reopen the terminal.")
    if sys.platform == "darwin":
        return "Install it with:  brew install ffmpeg"
    return ("Install it with your package manager (e.g. "
            "sudo apt install ffmpeg / sudo dnf install ffmpeg), or run "
            "'pip install fyp2mp3[ffmpeg]' for a bundled binary.")
