"""Shared service-layer primitives used by every service module.

Kept deliberately tiny: only things with more than one caller live here.
"""
from __future__ import annotations

from ..finder import extract_video_id


def canon_video_id(value: str | None) -> str | None:
    """Normalize an input to a video id: a YouTube URL -> its id, else the
    stripped bare value (a bare 11-char id passes through unchanged)."""
    if not value:
        return None
    vid = extract_video_id(value)
    return vid if vid else (value.strip() or None)
