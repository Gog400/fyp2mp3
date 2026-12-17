"""Local media-library bootstrapper (Pass 2).

Initializes the permanent SQLite registry from an existing library on disk:
scans a folder of audio/video files, extracts each file's YouTube video id
(embedded fyp2mp3 TXXX metadata first, then the ``[VIDEO_ID]`` filename
fallback), and upserts it into the registry as ``downloaded``.

This is how existing tracks become recognized for duplicate-*download*
protection and become available as seeds for new graphs — without migrating any
old JSON files. Files with no discoverable id are skipped and reported.
"""
from __future__ import annotations

import logging
from pathlib import Path

from . import metadata, registry

logger = logging.getLogger(__name__)

# Default media extensions the bootstrapper recognizes (audio + audio-from-video).
DEFAULT_EXTS = (".mp3", ".m4a", ".webm", ".opus")


def scan_local_library(
    folder: str | Path,
    exts: tuple[str, ...] = DEFAULT_EXTS,
) -> list[dict]:
    """Scan ``folder`` recursively; return one record per media file.

    Each record carries the resolved ``video_id``, where it came from
    (``id_source``: ``'embedded'`` or ``'filename'``, or None when absent), and
    the embedded fyp2mp3 metadata (if any) for richer tagging.
    """
    root = Path(folder)
    ext_set = {e.lower() for e in exts}
    records: list[dict] = []
    if not root.is_dir():
        return records
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if p.suffix.lower() not in ext_set:
            continue
        embedded = metadata.read_embedded(str(p)) or {}
        embedded_id = embedded.get("id")
        filename_id = metadata.extract_id_from_filename(p.name)
        if embedded_id:
            vid, id_source = str(embedded_id), "embedded"
        elif filename_id:
            vid, id_source = filename_id, "filename"
        else:
            vid, id_source = None, None
        records.append({
            "path": str(p),
            "name": p.name,
            "video_id": vid,
            "id_source": id_source,
            "meta": embedded,
        })
    return records


def bootstrap_folder(
    conn,
    folder: str | Path,
    *,
    source: str = "bootstrapped",
    exts: tuple[str, ...] = DEFAULT_EXTS,
    progress_cb=None,
) -> dict:
    """Upsert every discoverable track from ``folder`` as ``downloaded``.

    Returns ``{scanned, inserted, updated, skipped_no_id}``. ``inserted`` counts
    tracks new to the registry; ``updated`` counts already-known tracks whose
    metadata/path was enriched. Idempotent: safe to run repeatedly.
    """
    records = scan_local_library(folder, exts=exts)
    total = len(records)
    inserted = 0
    updated = 0
    skipped = 0
    for i, rec in enumerate(records):
        if progress_cb:
            progress_cb(i, total, rec["name"])
        vid = rec["video_id"]
        if not vid:
            skipped += 1
            continue
        meta = rec["meta"]
        created = registry.upsert_track(
            conn,
            vid,
            state="downloaded",
            title=meta.get("title", ""),
            artist=meta.get("artist", ""),
            url=meta.get("url", ""),
            source=source,
            album=meta.get("album", ""),
            genre=meta.get("genre", ""),
            file_path=rec["path"],
        )
        if created:
            inserted += 1
        else:
            updated += 1
    return {
        "scanned": total,
        "inserted": inserted,
        "updated": updated,
        "skipped_no_id": skipped,
    }