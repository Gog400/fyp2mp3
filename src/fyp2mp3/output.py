"""Console output helpers (JSON-friendly so an LLM can consume the CLI)."""
from __future__ import annotations

import json
from typing import Sequence

from .finder import Track


def tracks_to_json(tracks: Sequence[Track]) -> str:
    return json.dumps([t.to_dict() for t in tracks], ensure_ascii=False, indent=2)


def print_json(obj) -> None:
    """Print ``obj`` as indented, non-ascii-escaped JSON to stdout (LLM-ready).

    The single stdout-JSON printer used by every ``--json`` command, so the
    ``ensure_ascii=False, indent=2`` recipe lives in exactly one place.
    """
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def print_track_list(tracks: Sequence[Track]) -> None:
    for i, tr in enumerate(tracks, 1):
        artist = f" - {tr.artist}" if tr.artist else ""
        print(f"{i:>3}. {tr.title}{artist}\n     {tr.url}")