"""System service: version, resolved config, throttle-gate telemetry.

Everything ``config``/``version`` expose to the CLI, plus the atomic gate's
actual request timings (the same stats the CLI prints as a stderr ``#``
comment) so a frontend can show request pacing/load.
"""
from __future__ import annotations

from .. import __version__
from ..config import DEFAULT_CONFIG, load_config
from ..db import default_db_path
from ..throttle import gate_stats


def app_version() -> dict:
    return {"name": "fyp2mp3", "version": __version__}


def effective_config(cfg: dict) -> dict:
    """The resolved, layered configuration (file + env + overrides merged).

    Secrets-shaped keys (cookies/proxy/po_token) are redacted to a boolean
    presence marker so the payload is safe to render in a browser UI.
    """
    safe: dict = {}
    for key, value in cfg.items():
        if key.startswith("_"):
            # Internal bookkeeping (e.g. `_settings_base`) is not configuration.
            continue
        if key in ("cookies_from_browser", "cookies_file", "proxy", "po_token",
                   "user_agent"):
            safe[key] = bool(value)
        else:
            safe[key] = value
    safe["_db_path"] = str(cfg.get("db_path") or default_db_path())
    return safe


def config_defaults_yaml() -> str:
    """The built-in defaults as YAML (the ``config --dump`` payload)."""
    import yaml

    return yaml.safe_dump(DEFAULT_CONFIG, sort_keys=False)


def throttle_stats() -> dict:
    """The atomic gate's ACTUAL timings for this process (avg/max/min_gap)."""
    s = gate_stats()
    return {
        "requests": s["requests"],
        "waited_seconds": round(float(s["waited"]), 2),
        "avg_seconds": round(float(s["avg"]), 2),
        "max_seconds": round(float(s["max"]), 2),
        "min_gap_seconds": (round(float(s["min_gap"]), 2)
                            if s.get("min_gap") is not None else None),
        "effective_delay_seconds": round(float(s["effective_delay"]), 2),
    }


def resolve_config(path: str | None = None,
                   overrides: dict | None = None) -> dict:
    """Load the layered config (the entry point both CLI and API share)."""
    return load_config(path=path, overrides=overrides)


def clear_app_data(cfg: dict) -> dict:
    """Wipe ALL application data from the database.

    Destroys every registry record, graph workspace (sessions/nodes/edges/
    discards), download-queue row and event-log entry, and resets the queue
    control row. **STRICT NON-DESTRUCTIVE PATH**: this function performs NO file
    I/O — it only runs SQL ``DELETE`` statements, so actual audio/media files on
    disk are never touched, modified, or deleted.
    """
    from .. import db, registry
    from ..registry import utc_now_iso

    db.ensure_db(cfg)
    now = utc_now_iso()
    counts: dict[str, int] = {}
    with db.open_db(cfg) as conn:
        # Children first (FK cascade makes order flexible, but be explicit):
        counts["edges"] = conn.execute("DELETE FROM graph_edges").rowcount
        counts["nodes"] = conn.execute("DELETE FROM graph_nodes").rowcount
        counts["discards"] = conn.execute("DELETE FROM graph_discards").rowcount
        counts["sessions"] = conn.execute("DELETE FROM sessions").rowcount
        counts["queue_items"] = conn.execute("DELETE FROM download_queue").rowcount
        counts["tracks"] = conn.execute("DELETE FROM tracks").rowcount
        counts["events"] = registry.clear_events(conn)
        conn.execute(
            "INSERT INTO queue_control (id, paused, updated_at) "
            "VALUES (1, 0, ?) ON CONFLICT(id) DO UPDATE SET paused=0, "
            "heartbeat=NULL, output_dir='', updated_at=?",
            (now, now),
        )
    counts["reset"] = True
    return counts
