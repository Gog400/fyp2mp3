"""MP3 metadata read/write for fyp2mp3.

Each downloaded track gets:
  * standard ID3 tags  -> title, artist, album, genre (music-player friendly)
  * one custom TXXX tag `fyp2mp3` -> a JSON blob of machine-read unique YouTube
    metadata: {id, url, title, artist, source, ...}.

`expand` uses these embedded IDs as its seed set; `inspect` reads them back.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

try:
    from mutagen.id3 import (
        ID3,
        ID3NoHeaderError,
        APIC,
        TALB,
        TCON,
        TIT2,
        TPE1,
        TXXX,
    )
    _HAVE_MUTAGEN = True
except Exception:  # pragma: no cover - import guard
    ID3 = ID3NoHeaderError = APIC = TALB = TCON = TIT2 = TPE1 = TXXX = None
    _HAVE_MUTAGEN = False

# Frame descriptors that mark our JSON tag. New writes use ``TXXX_DESC``; the
# legacy descriptor from the pre-rename ("ytmp3") era is still READ (and
# cleared on re-embed), so already-tagged files keep working and get migrated
# forward the next time they're re-tagged.
TXXX_DESC = "fyp2mp3"
_LEGACY_TXXX_DESC = "ytmp3"
_TXXX_DESCS = (TXXX_DESC, _LEGACY_TXXX_DESC)

# yt-dlp default filenames end with the id in brackets: "POISON GIRL [ARiCecTP048]"
_ID_IN_FILENAME_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]\s*$")


def extract_id_from_filename(name: str) -> Optional[str]:
    """Pull the trailing ``[VIDEO_ID]`` out of a filename, if present."""
    if not name:
        return None
    stem = Path(name).stem
    m = _ID_IN_FILENAME_RE.search(stem)
    if m:
        return m.group(1)
    # Some users wrap the id as "(id=VIDEO_ID)"; loose fallback:
    m = re.search(r"\(?(?:id[=:]?\s*)?([A-Za-z0-9_-]{11})\s*\)?\s*$", stem)
    return m.group(1) if m else None


def clean_artist(name) -> str:
    """Strip YouTube auto-generated ' - Topic' suffix from artist names."""
    if not isinstance(name, str):
        return ""
    name = name.strip()
    suffix = " - Topic"
    if name.endswith(suffix) and len(name) > len(suffix):
        return name[: -len(suffix)].strip()
    return name


def _open_id3(filepath: str) -> Optional[ID3]:
    """Shared read guard: the file's ID3 object, or None.

    Returns None when mutagen is unavailable or the file can't be read as a
    tag. Every reader uses this instead of repeating the guard + try/except
    preamble, and ``read_all`` uses it to parse a file exactly once.
    """
    if not _HAVE_MUTAGEN:
        return None
    try:
        return ID3(str(filepath))
    except Exception:
        return None


def _open_or_new_id3(filepath: str) -> ID3:
    """ID3 handle for writing; starts a fresh empty tag when none exists."""
    try:
        return ID3(str(filepath))
    except ID3NoHeaderError:
        return ID3()


def embed(filepath: str, meta: dict, preserve_standard: bool = False) -> bool:
    """Write standard tags + the fyp2mp3 TXXX JSON frame into an MP3.

    With ``preserve_standard=True`` only the machine-readable TXXX JSON frame
    is written/updated; existing player-facing tags are left untouched.
    """
    if not _HAVE_MUTAGEN:
        logger.warning("mutagen not available; skipping MP3 tag embedding")
        return False
    song_path = str(filepath)
    meta = dict(meta)
    try:
        audio = _open_or_new_id3(song_path)

        # Normalize the artist ("- Topic" suffix) once, BEFORE it reaches both
        # the standard tag and the machine-readable JSON frame, so they agree.
        if meta.get("artist"):
            meta["artist"] = clean_artist(meta["artist"])

        for desc in _TXXX_DESCS:
            audio.delall(f"TXXX:{desc}")
        if not preserve_standard:
            # Standard, music-player friendly tags.
            if meta.get("title"):
                audio.add(TIT2(encoding=3, text=[str(meta["title"])]))
            if meta.get("artist"):
                audio.add(TPE1(encoding=3, text=[meta["artist"]]))
            if meta.get("album"):
                audio.add(TALB(encoding=3, text=[str(meta["album"])]))
            if meta.get("genre"):
                audio.add(TCON(encoding=3, text=[str(meta["genre"])]))
        # Machine-readable JSON payload.
        audio.add(
            TXXX(
                encoding=3,
                desc=TXXX_DESC,
                text=[json.dumps(meta, ensure_ascii=False)],
            )
        )
        # ID3v2.3: widest player compatibility for tags AND embedded artwork.
        audio.save(song_path, v2_version=3)
        return True
    except Exception as exc:
        logger.warning("failed to embed tags into %s: %s", filepath, exc)
        return False


def embed_artwork(filepath: str, data: bytes, mime: str = "image/jpeg") -> bool:
    """Attach a cover image (front-cover APIC frame) to an MP3.

    IMPORTANT: the APIC description must be EMPTY. gstreamer's id3demux (what
    Rhythmbox reads) skips cover images whose APIC description is non-empty,
    even though VLC/taglib accept them. An empty description yields the frame
    key ``APIC::`` — matching known-good files that Rhythmbox displays.
    """
    if not _HAVE_MUTAGEN:
        logger.warning("mutagen not available; skipping artwork embed")
        return False
    song_path = str(filepath)
    try:
        audio = _open_or_new_id3(song_path)
        audio.delall("APIC")
        audio.add(
            APIC(
                encoding=3,
                mime=mime,
                type=3,  # 3 == front cover
                desc="",
                data=data,
            )
        )
        # ID3v2.3: widest player compatibility for embedded artwork.
        audio.save(song_path, v2_version=3)
        # Verify the cover actually landed before claiming success. If the save
        # was a no-op or silently dropped the APIC frame, report failure so
        # callers don't tell the user the artwork was attached when it wasn't.
        written = read_artwork(song_path)
        if written is None or not written:
            logger.warning("artwork save reported success for %s but no front "
                           "cover APIC frame is present", filepath)
            return False
        return True
    except Exception as exc:
        logger.warning("failed to embed artwork into %s: %s", filepath, exc)
        return False


def get_id3_version(filepath: str) -> Optional[tuple]:
    """Return the file's ID3 version as (major, minor, rev), or None."""
    audio = _open_id3(filepath)
    if audio is None:
        return None
    v = audio.version
    return tuple(v) if v else None


def normalize_tag_version(filepath: str, version: int = 3) -> bool:
    """Re-save an MP3's ID3 tag as ``version`` (e.g. 3 = ID3v2.3).

    Many players (VLC track properties, etc.) read embedded artwork reliably
    only from ID3v2.3. No-op if already at that version. Returns True on success.

    Note: mutagen reports versions as (2, minor, rev) — the sub-version is the
    ``minor`` field, so "already v2.3" is ``current[:2] == (2, 3)``.
    """
    if not _HAVE_MUTAGEN:
        return False
    song_path = str(filepath)
    current = get_id3_version(song_path)
    if current and current[:2] == (2, version):
        return True  # already at the requested version
    try:
        try:
            audio = ID3(song_path)
        except ID3NoHeaderError:
            return True  # nothing to re-encode
        audio.save(song_path, v2_version=version)
        return True
    except Exception as exc:
        logger.warning("failed to re-save %s as ID3v2.%d: %s",
                       filepath, version, exc)
        return False


def _read_artwork_from(audio) -> Optional[bytes]:
    """Front-cover (APIC type 3) image bytes from an open ID3 object."""
    for key, frame in audio.items():
        if isinstance(frame, APIC) and frame.type == 3:
            return bytes(frame.data)
    return None


def read_artwork(filepath: str) -> Optional[bytes]:
    """Return embedded front-cover image bytes, or None."""
    audio = _open_id3(filepath)
    return _read_artwork_from(audio) if audio is not None else None


def _read_embedded_from(audio) -> Optional[dict]:
    """The fyp2mp3 JSON dict from an open ID3 object's TXXX tag, or None."""
    for key, frame in audio.items():
        if isinstance(frame, TXXX) and frame.desc in _TXXX_DESCS:
            payload = frame.text[0] if frame.text else ""
            try:
                return json.loads(payload)
            except (ValueError, TypeError):
                return None
    return None


def read_embedded(filepath: str) -> Optional[dict]:
    """Return the fyp2mp3 JSON dict embedded in an MP3's TXXX tag, or None."""
    audio = _open_id3(filepath)
    return _read_embedded_from(audio) if audio is not None else None


def _frame_text(frame) -> str:
    """Render a mutagen frame's display value as a plain string."""
    try:
        return str(frame)
    except Exception:
        return ""


def _read_standard_from(audio) -> dict:
    """Standard tags as friendly keys from an open ID3 object.

    Returns lowercase-friendly keys (title/artist/album/genre) plus their
    raw frame-id aliases (tit2/tpe1/talb/tcon) for downstream users.
    """
    out = {}
    mapping = {
        "title": "TIT2",
        "artist": "TPE1",
        "album": "TALB",
        "genre": "TCON",
    }
    for friendly, frame_id in mapping.items():
        f = audio.get(frame_id)
        if f:
            out[friendly] = _frame_text(f)
            out[frame_id.lower()] = _frame_text(f)  # raw alias
    return out


def read_standard(filepath: str) -> dict:
    """Read the common standard tags as friendly keys.

    Returns lowercase-friendly keys (title/artist/album/genre) plus their
    raw frame-id aliases (tit2/tpe1/talb/tcon) for downstream users.
    """
    audio = _open_id3(filepath)
    return _read_standard_from(audio) if audio is not None else {}


def read_all(filepath: str) -> dict:
    """Standard tags plus the embedded fyp2mp3 payload, if present.

    Parses the file's ID3 tag exactly ONCE (via ``_open_id3``) and farms the
    reads out to the shared ``_read_*_from`` helpers, instead of every reader
    re-opening the file.
    """
    audio = _open_id3(filepath)
    if audio is None:
        return {}
    info = _read_standard_from(audio)
    embedded = _read_embedded_from(audio)
    if embedded:
        info["fyp2mp3"] = embedded
    art = _read_artwork_from(audio)
    if art:
        info["artwork"] = f"{len(art)} bytes"
    ver = audio.version
    if ver:
        info["id3v2"] = ".".join(str(v) for v in ver)
    return info


def scan_folder(folder: str) -> list[dict]:
    """Scan a folder recursively, returning per-file embedded metadata."""
    root = Path(folder)
    entries: list[dict] = []
    if not root.is_dir():
        return entries
    for p in sorted(root.rglob("*.mp3")):
        meta = read_embedded(str(p))
        entries.append(
            {"path": str(p), "name": p.name, "meta": meta, "has_id": bool(meta and meta.get("id"))}
        )
    return entries