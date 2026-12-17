"""Cross-platform locations for fyp2mp3's local state.

A **source checkout** (``git clone`` + ``./fyp2mp3.sh``, or ``pip install -e .``)
keeps everything inside the repo — the DB, ``config.yaml`` and the thumbnail
cache stay exactly where they have always been, so nothing moves under an
existing user.

A **regular install** (``pip install fyp2mp3`` / ``pipx install fyp2mp3``) has
no writable repo, so state moves to the platform's per-user directories:

===========  ==========================================  ===================================
OS           data (DB, output defaults)                  cache / config
===========  ==========================================  ===================================
Windows      ``%LOCALAPPDATA%\\fyp2mp3``                  ``%APPDATA%\\fyp2mp3``
macOS        ``~/Library/Application Support/fyp2mp3``   ``~/Library/Caches/fyp2mp3``
Linux        ``${XDG_DATA_HOME:-~/.local/share}/fyp2mp3``  ``~/.cache/fyp2mp3``
===========  ==========================================  ===================================

``platformdirs`` is used when it is installed; otherwise the same locations
are derived from the environment directly, so this module has no hard
dependency.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "fyp2mp3"


def _platformdirs():
    try:  # optional, but the canonical answer when present
        import platformdirs  # type: ignore
        return platformdirs
    except Exception:  # noqa: BLE001 - absence is fine
        return None


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def is_windows() -> bool:
    return sys.platform.startswith("win")


def is_macos() -> bool:
    return sys.platform == "darwin"


def source_root() -> Path | None:
    """The checkout root when running from a source tree, else ``None``.

    Detected by the ``src/`` layout plus a neighbouring ``pyproject.toml`` —
    true both for a plain clone and for an editable install.
    """
    here = Path(__file__).resolve()
    # <root>/src/fyp2mp3/paths.py -> <root>
    root = here.parent.parent.parent
    try:
        if (root / "pyproject.toml").is_file() and (root / "src" / APP_NAME).is_dir():
            return root
    except OSError:
        pass
    return None


def user_data_dir() -> Path:
    """Per-user data dir (the default home for the SQLite database)."""
    pd = _platformdirs()
    if pd is not None:
        return Path(pd.user_data_dir(APP_NAME))
    if is_windows():
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        return Path(base) / APP_NAME if base else _home() / "AppData" / "Local" / APP_NAME
    if is_macos():
        return _home() / "Library" / "Application Support" / APP_NAME
    base = os.environ.get("XDG_DATA_HOME") or str(_home() / ".local" / "share")
    return Path(base) / APP_NAME


def user_config_dir() -> Path:
    """Per-user config dir (where an installed copy looks for ``config.yaml``)."""
    pd = _platformdirs()
    if pd is not None:
        return Path(pd.user_config_dir(APP_NAME))
    if is_windows():
        base = os.environ.get("APPDATA")
        return Path(base) / APP_NAME if base else _home() / "AppData" / "Roaming" / APP_NAME
    if is_macos():
        return _home() / "Library" / "Application Support" / APP_NAME
    base = os.environ.get("XDG_CONFIG_HOME") or str(_home() / ".config")
    return Path(base) / APP_NAME


def user_cache_dir() -> Path:
    """Per-user cache dir (proxied thumbnails, etc.)."""
    pd = _platformdirs()
    if pd is not None:
        return Path(pd.user_cache_dir(APP_NAME))
    if is_windows():
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP")
        return Path(base) / APP_NAME / "Cache" if base else _home() / "AppData" / "Local" / APP_NAME / "Cache"
    if is_macos():
        return _home() / "Library" / "Caches" / APP_NAME
    base = os.environ.get("XDG_CACHE_HOME") or str(_home() / ".cache")
    return Path(base) / APP_NAME


def ensure_dir(path: Path) -> Path:
    """Create ``path`` (and parents) if needed and return it."""
    path.mkdir(parents=True, exist_ok=True)
    return path


def default_db_path() -> Path:
    """Default SQLite file: repo root in a checkout, user data dir otherwise."""
    root = source_root()
    if root is not None:
        return root / f"{APP_NAME}.db"
    return user_data_dir() / f"{APP_NAME}.db"


def default_cache_dir() -> Path:
    """Default cache root: repo root in a checkout, user cache dir otherwise."""
    root = source_root()
    if root is not None:
        return root / "cache"
    return user_cache_dir()


def config_candidates() -> list[Path]:
    """Where ``config.yaml`` is auto-discovered, in precedence order."""
    out = [Path.cwd() / "config.yaml"]
    root = source_root()
    if root is not None:
        out.append(root / "config.yaml")
    out.append(user_config_dir() / "config.yaml")
    return out
