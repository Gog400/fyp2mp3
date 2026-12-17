"""Music finder: similar/recommended tracks straight from YouTube.

Strategy (primary): the watch page's radio mix. YouTube retired the
``RD<video_id>`` *playlist* (it now answers "This playlist type is
unviewable"), but the innertube ``/next`` endpoint still accepts
``playlistId: RD<vid>`` and returns the mix as the watch page's
related-videos panel (``lockupViewModel`` entries, with a legacy
``compactVideoRenderer`` fallback). We call that endpoint directly with a
context harvested from the watch page — the same two requests the web
player makes.
Strategy (fallback): the legacy ``RD<vid>`` playlist flat-extract (kept for
contexts where it still works) and ``ytsearch`` for free-text queries.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Optional

from .downloader import build_ydl_opts, _SafeSortYoutubeDL
from . import credits
from .metadata import clean_artist

logger = logging.getLogger(__name__)

_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
# The captured id must be cleanly delimited ([&?#/] or end) so a longer id in a
# URL (e.g. a 13-char playlist id) is never truncated down to a wrong 11-char id.
_URL_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?.*?v=|shorts/|embed/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})(?=[&?#/]|$)"
)


def _is_video_id(vid) -> bool:
    """True iff ``vid`` is a valid 11-char YouTube video id.

    Playlist/collection ids (13+ chars, usually ``PL...``) are NOT video ids and
    must never be treated as a track — handing one to yt-dlp makes it download a
    whole playlist.
    """
    return bool(vid and _VIDEO_ID_RE.fullmatch(str(vid)))


def is_video_reference(value) -> bool:
    """True iff ``value`` references a single video (has a valid 11-char id).

    Used as a download-input guard: playlist/collection refs (or bare ``PL...``
    playlist ids) are rejected so yt-dlp never silently expands a playlist into
    many downloads.
    """
    return extract_video_id(value) is not None

# Mixed legacy extractors are fine here; we only drive the youtube backend.
RADIO_PLAYLIST = "RD{vid}"


@dataclass
class Track:
    id: str
    url: str
    title: str
    artist: str | None = None
    source: str = "radio"
    # Track length in seconds (None when the payload does not expose it). Used
    # to auto-discard overly long recommendations during graph expansion.
    duration: int | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "url": self.url,
            "title": self.title,
            "artist": clean_artist(self.artist),
            "source": self.source,
        }


_DURATION_STR = re.compile(r"^(?:(\d{1,3}):)?(\d{1,2}):(\d{2})$")


def _parse_duration_str(value) -> int | None:
    """Parse ``MM:SS`` / ``H:MM:SS`` (or raw seconds) into seconds, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, dict):
        value = value.get("simpleText") or "".join(
            r.get("text", "") for r in (value.get("runs") or []))
    s = str(value or "").strip()
    if not s:
        return None
    m = _DURATION_STR.match(s)
    if not m:
        return None
    h = int(m.group(1)) if m.group(1) else 0
    return h * 3600 + int(m.group(2)) * 60 + int(m.group(3))


def _first_duration_str(obj, _depth: int = 0) -> int | None:
    """Best-effort first duration found in a renderer dict.

    Walks nested badge/overlay text rather than trusting one card shape:
    related-video cards have moved over YouTube's generations, e.g.

      * ``compactVideoRenderer``       -> ``lengthText`` (runs/simpleText)
      * ``lockupViewModel`` (2026+)    -> ``contentImage.thumbnailViewModel.
         overlays[].thumbnailBottomOverlayViewModel.badges[].
         thumbnailBadgeViewModel.text`` like ``"4:04"``

    Returns the first duration-shaped value found in document order (the
    thumbnail overlay precedes the title text), else None. A bound on depth
    keeps a hostile/structural response from exploding the scan.
    """
    if _depth > 10 or obj is None or isinstance(obj, bool):
        return None
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == "lengthText":
                dur = _parse_duration_str(value)
                if dur is not None:
                    return dur
            if key == "text" and isinstance(value, str):
                dur = _parse_duration_str(value)
                if dur is not None:
                    return dur
            dur = _first_duration_str(value, _depth + 1)
            if dur is not None:
                return dur
    elif isinstance(obj, list):
        for value in obj:
            dur = _first_duration_str(value, _depth + 1)
            if dur is not None:
                return dur
    return None


def extract_video_id(value: str) -> Optional[str]:
    """Return a YouTube video id from a URL or a bare 11-char id, else None."""
    if not value:
        return None
    m = _URL_RE.search(value)
    if m:
        return m.group(1)
    if _VIDEO_ID_RE.fullmatch(value.strip()):
        return value.strip()
    return None


def to_watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


# --------------------------------------------------------------------------- #
# metadata extraction / Artist - Title parsing
# --------------------------------------------------------------------------- #
# Delimiters that reliably separate "Artist - Title". Requiring whitespace on
# BOTH sides means we never split asymmetric dashes (their order is ambiguous),
# nor the `|` / `⎟` / `//` mix/playlist/version separators (those are
# descriptors, not artist delimiters — never an artist). Only the FIRST
# occurrence is a delimiter: multi-dash titles ("wiv - i love u. - slowed + reverb")
# split once, leaving the rest of the string as the title.
_ARTIST_TITLE_SPLIT = re.compile(r"\s+(?:-|–|—|•|·)\s+")

# Official auto-generated "Artist - Topic" channel suffix (yt-dlp topic
# channels); the ONLY channel/uploader we ever accept as an artist source.
_TOPIC_SUFFIX = re.compile(r"\s+-\s+Topic\s*$", re.IGNORECASE)

# --- featured-artist credits + YouTube noise tags --------------------------- #
# Feature markers: feat. / ft. / featuring / f. (and bracketed with/w/).
_FEATURE_WORD = r"(?:feat\.?|ft\.?|featuring|f\.?)"
# Features wrapped in parentheses/brackets: (feat. Artist B), [ft. Artist B],
# (with Artist B). `with`/`w/` are allowed here because they clearly introduce
# a credited artist inside a bounded tag.
_BRACKET_FEATURE_RE = re.compile(
    rf"\s*[\(\[]\s*(?:{_FEATURE_WORD}|with|w/)\s*([^()\[\]]+?)\s*[\)\]]\s*",
    re.IGNORECASE,
)
# Inline feature credits (feat./ft./featuring/f.). `with`/`w/` are deliberately
# NOT matched inline: "With You" / "Dance With Me" are legitimate titles, so an
# inline `with` is only treated as a feature when it is bracket-wrapped above.
_INLINE_FEATURE_RE = re.compile(
    rf"\s*(?:{_FEATURE_WORD})\s+([A-Za-z0-9\u00C0-\u024F].*)$",
    re.IGNORECASE,
)
# Standard YouTube upload noise tags stripped from titles (case-insensitive):
# (Official Video), (Official Music Video), [Official Lyric Video], (Audio),
# (Official Audio), (Visualizer), (Official Release), (Lyrics), etc.
_NOISE_TAGS_RE = re.compile(
    r"\s*[\(\[]\s*(?:(?:official|music\s*video|lyric\s*video|lyrics|video|audio|release|visualizer)\s*)+[\)\]]\s*",
    re.IGNORECASE,
)


def _normalize_feat_name(name: str) -> str:
    """Trim a captured feature artist name (collapse spaces, drop stray tags)."""
    n = _NOISE_TAGS_RE.sub(" ", name or "")
    n = re.sub(r"\s+", " ", n)
    return n.strip(" ,.-–—•·|")


def _clean_title_and_features(title: str) -> tuple[str, list[str]]:
    """Strip YouTube noise tags and pull featured artists out of ``title``.

    Returns ``(clean_title, featured_artists)``. Bracket/paren features
    (including ``with``/``w/``) and inline ``feat./ft./featuring/f.`` credits
    are captured; a bare inline ``with`` in a real song title is left alone.
    """
    t = (title or "").strip()
    if not t:
        return "", []
    featured: list[str] = []

    def _bracket(m):
        name = _normalize_feat_name(m.group(1))
        if name and name not in featured:
            featured.append(name)
        return " "

    t = _BRACKET_FEATURE_RE.sub(_bracket, t)      # pull (feat. B) / [ft. B] / (with B)
    t = _NOISE_TAGS_RE.sub(" ", t)                # drop (Official Video) etc.
    m = _INLINE_FEATURE_RE.search(t)              # inline feat./ft./featuring
    if m:
        name = _normalize_feat_name(m.group(1))
        if name and name not in featured:
            featured.append(name)
        t = t[: m.start()].strip()
    t = re.sub(r"\s+", " ", t).strip(" -–—•·|,")
    return t, featured


def _finalize_metadata(title: str, artist: str | None) -> tuple[str | None, str]:
    """Clean ``title`` (noise + features) and append featured artists to ``artist``."""
    clean_title, featured = _clean_title_and_features(title)
    if featured and artist:
        artist = f"{artist} feat. {', '.join(featured)}"
    return artist, clean_title


def normalized_track_key(title: str, artist: str | None) -> tuple[str, str]:
    """Canonical duplicate-detection key: lowercased, noise-stripped (artist, title).

    Official Video / Audio / Lyric-Video uploads of the same song normalize to
    the same key, so graph expansion can refuse the second one instead of adding
    a duplicate node.
    """
    def norm(s: str | None) -> str:
        s = _NOISE_TAGS_RE.sub(" ", s or "")
        s = re.sub(r"[\W_]+", " ", s).strip()
        return s.lower()
    return (norm(artist), norm(title))


def split_artist_title(title: str) -> tuple[str | None, str]:
    """Parse ``(artist, title)`` out of an ``Artist - Title``-style string.

    Splits on the first spaced dash / en-dash / em-dash / bullet only. When no
    such delimiter is present the whole string is kept as the title and artist
    is ``None``. Mix/playlist descriptors split by ``|``/``⎟``/``//`` are never
    used as an artist delimiter.
    """
    t = (title or "").strip()
    if not t:
        return None, ""
    m = _ARTIST_TITLE_SPLIT.search(t)
    if not m:
        return None, t
    left = t[: m.start()].strip()
    right = t[m.end():].strip()
    if not left or not right:
        return None, t
    return left, right


def _strip_artist_prefix(title: str, artist: str | None) -> str:
    """Remove a leading ``{artist} <sep>`` prefix from ``title`` if present.

    Guarantees a track's title never keeps the artist name embedded, even when
    the artist came from structured yt-dlp metadata and the ``track`` field
    still contained the full ``Artist - Title`` string.
    """
    if not artist or not title:
        return title
    artist = artist.strip()
    if not artist:
        return title
    t = title.strip()
    m = re.match(
        r"^\s*" + re.escape(artist) + r"\s+(?:-|–|—|•|·)\s+", t, re.IGNORECASE
    )
    if m:
        return t[m.end():].strip()
    return title


def _parse_artist_title(raw_title: str, artist: str | None = None) -> tuple[str | None, str]:
    """Canonical (artist, title) extraction shared by every ingestion path.

    Splits ``Artist - Title``-style titles; falls back to an explicit
    ``artist`` (structured metadata or a card byline) when the title has no
    clean delimiter; strips the artist's name from the title; and cleans the
    title (featured-artist credits extracted, YouTube noise tags stripped).
    """
    split_artist, split_title = split_artist_title(raw_title)
    final_artist = split_artist or artist or None
    if not final_artist:
        clean_title, _ = _clean_title_and_features(split_title or raw_title)
        return None, clean_title
    clean_title = _strip_artist_prefix(split_title or raw_title, final_artist)
    return _finalize_metadata(clean_title, final_artist)


def normalize_track_meta(title: str, artist: str | None) -> tuple[str | None, str]:
    """Clean ``(artist, title)`` at **persistence** time (a safety net).

    Every pull path (graph expansion, find/search, resolve) saves through this
    so a raw ``Artist - Title`` title can never be written to SQLite without
    its artist split out and its noise/feature tags cleaned. Already-clean
    metadata passes through untouched; a title that legitimately contains a dash
    is never double-parsed.
    """
    if artist and str(artist).strip():
        return _finalize_metadata(title, artist)
    return _parse_artist_title(title, artist)


# Version/compilation hints that mark a card's secondary line as a MIX/playlist
# descriptor rather than a real artist (the strict channel guardrail): we never
# persist such names as an artist.
_DESCRIPTOR_WORDS = (
    " mix", "mix ", " remix", "remix ", "repost", "slowed", "reverb",
    "playlist", "edition", " loop", "loop ", "hour", " vol", " \u2661",
    " \u271d",
)


def _looks_like_descriptor(name: str) -> bool:
    """True when ``name`` reads as a mix/version descriptor, not an artist."""
    low = f" {str(name).lower()} "
    return any(w in low for w in _DESCRIPTOR_WORDS)


def _same_text(a: str, b: str) -> bool:
    """Case/punctuation-insensitive equality (a byline must differ from the title)."""
    def norm(s):
        s = re.sub(r"[^0-9a-z\u00c0-\u024f]+", " ", str(s or "").lower())
        return re.sub(r"\s+", " ", s).strip()
    na, nb = norm(a), norm(b)
    return bool(na) and na == nb


def _structured_artist(info: dict) -> str | None:
    """yt-dlp structured music metadata (``artists`` / ``artist`` / ``creator``)."""
    for key in ("artists", "artist", "creator"):
        val = info.get(key)
        if isinstance(val, list):
            val = val[0] if val else None
        if val:
            name = str(val).strip()
            if name:
                return name
    return None


def _topic_artist(info: dict) -> str | None:
    """Official auto-generated ``Artist - Topic`` channel only (strict guardrail).

    Generic ``uploader``/``channel`` names (repost, slowed/reverb or mix
    channels, personal uploaders) are NEVER used as an artist.
    """
    for key in ("channel", "uploader"):
        name = info.get(key)
        if not name:
            continue
        name = str(name).strip()
        if _TOPIC_SUFFIX.search(name):
            return _TOPIC_SUFFIX.sub("", name).strip() or None
    return None


def extract_track_metadata(info: dict, fallback_title: str = "") -> tuple[str | None, str]:
    """Clean ``(artist, title)`` for a yt-dlp ``info``/entry dict.

    Preference order:
      1. structured music metadata (``artists``/``artist``/``creator`` + ``track``);
      2. ``Artist - Title`` delimiter parsing of the raw title;
      3. official auto-generated ``Artist - Topic`` channel (suffix stripped);
      4. video **description credits** ("Provided to YouTube by ..." /
         "Music in this video" blocks, matched against the title) and official
         artist channels (VEVO / verified channels) — see ``credits``.

    Returns ``artist=None`` when nothing resolves — callers persist NULL rather
    than inventing a placeholder.
    """
    raw_title = (info.get("title") or fallback_title or "").strip()
    artist = _structured_artist(info)
    if artist:
        title = (info.get("track") or "").strip()
        if not title:
            _, title = split_artist_title(raw_title)
            title = title or raw_title
        # Even a structured `track` may carry the full "Artist - Title" string.
        return _finalize_metadata(_strip_artist_prefix(title, artist), artist)
    split_artist, split_title = split_artist_title(raw_title)
    if split_artist:
        return _finalize_metadata(split_title, split_artist)
    clean_title, featured = _clean_title_and_features(raw_title)
    topic = _topic_artist(info)
    if topic:
        return _finalize_metadata(_strip_artist_prefix(clean_title, topic), topic)
    extra = credits.artist_from_info(info, clean_title)
    if extra:
        return _finalize_metadata(_strip_artist_prefix(clean_title, extra), extra)
    return None, clean_title


def fetch_video_metadata(video_id: str, cfg: dict) -> Optional[dict]:
    """Full (non-downloading) yt-dlp metadata for ONE video, gated.

    Used by artist recovery: the recommendation radio only returns title/byline
    cards, so the description credits / official-channel fields need a real
    per-video extraction. It runs through :func:`_extract`, i.e. one
    ``BACKGROUND_FETCH`` scheduler slot and the atomic throttle gate, so it can
    never fire back-to-back with anything else YouTube-facing.
    """
    if not _is_video_id(video_id):
        return None
    opts = build_ydl_opts(cfg, for_audio=False)
    opts.update({"skip_download": True, "noplaylist": True, "playlistend": 1})
    return _extract(to_watch_url(video_id), opts, cfg,
                    warn="metadata extraction", warn_arg=video_id)
def _flat_opts(cfg: dict) -> dict:
    """yt-dlp opts for cheap, non-downloading extraction."""
    opts = build_ydl_opts(cfg, for_audio=False)
    opts.update(
        {
            "extract_flat": "in_playlist",  # return lightweight entries
            "skip_download": True,
            "noplaylist": False,
            "playlistend": 1,  # placeholder; overridden per call if needed
        }
    )
    return opts


def _extract(url: str, opts: dict, cfg: dict, *, warn: str, warn_arg: str):
    """Atomic, non-downloading extraction through the throttle gate.

    ``opts`` come from ``build_ydl_opts``, so every HTTP request inside the
    extraction is paced by the ``_SafeSortYoutubeDL.urlopen`` hook carrying
    ``cfg`` — no explicit pre-gate here (it would double-count the first
    request). Failures are logged with ``warn``/``warn_arg`` and return None —
    one shared failure path for every finder extraction instead of three
    bespoke copies.

    Scheduler safety net: this is the one choke point every metadata/radio/
    search extraction funnels through, so it acquires a ``BACKGROUND_FETCH``
    slot. When the caller already holds a slot (every service-layer path does)
    the acquisition is a re-entrant no-op; when a stray caller invokes finder
    functions directly (CLI tools, future code), the extraction still can't
    run in parallel with a download or an interactive action.
    """
    import time as _time

    from . import scheduler as _scheduler

    with _scheduler.slot(_scheduler.Priority.BACKGROUND_FETCH,
                         f"extract {warn_arg}"):
        t0 = _time.monotonic()
        try:
            with _SafeSortYoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:  # network / extraction hiccup
            logger.warning("%s failed for %s: %s", warn, warn_arg, exc)
            return None
    logger.debug("extract %s(%s) took %.1fs", warn, warn_arg,
                 _time.monotonic() - t0)
    return info


def find_radio_for(seed_id: str, cfg: dict, limit: int = 25) -> list[Track]:
    """Return related tracks via the auto-generated radio mix for a seed.

    Primary path: the innertube ``/next`` endpoint with ``playlistId: RD<vid>``.
    YouTube's ``RD`` *playlist* pages were retired ("This playlist type is
    unviewable") — the mix now only surfaces through the watch page's
    related panel, which this endpoint backs. Every request is gated by the
    throttle (the urlopen hook carries ``cfg``), so this stays polite.
    Fallback path: the legacy ``RD<vid>`` playlist flat-extract.
    """
    tracks = _radio_via_next(seed_id, cfg, limit)
    if tracks:
        return tracks
    logger.info("radio /next returned nothing for %s; trying legacy RD playlist",
                seed_id)
    url = to_watch_url(seed_id) + f"&list={RADIO_PLAYLIST.format(vid=seed_id)}"
    opts = _flat_opts(cfg)
    opts["playlistend"] = limit
    info = _extract(url, opts, cfg, warn="radio extraction", warn_arg=seed_id)
    if not info:
        return []
    return _tracks_from_entries(info.get("entries") or [], seed_id)


def _extract_ytcfg_context(html: str) -> dict | None:
    """Parse the watch page's INNERTUBE_CONTEXT object out of ytcfg.set(...).

    Brace-counting, not a regex terminator: the key that follows
    ``INNERTUBE_CONTEXT`` in the page source changes over time (it was
    ``INNERTUBE_CONTEXT_IDENTITY``, now something else), so any fixed
    "match until <next key>" regex rots. Returns None when absent.
    """
    marker = html.find('"INNERTUBE_CONTEXT"')
    if marker < 0:
        return None
    seg = html[marker:marker + 8000]
    start = seg.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i, ch in enumerate(seg[start:], start=start):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(seg[start:i + 1])
                except ValueError:
                    return None
    return None


def _radio_via_next(seed_id: str, cfg: dict, limit: int) -> list[Track]:
    """Fetch the radio mix via the innertube ``/next`` endpoint.

    Two gated requests: the watch page (harvests the API key + client
    context), then the ``/next`` POST with ``playlistId: RD<seed>``. The mix
    lives in the response's related-videos panel, which as of 2026-12 uses
    ``lockupViewModel`` entries (older responses used
    ``compactVideoRenderer`` / ``playlistPanelVideoRenderer`` — all parsed).

    Scheduler safety net: like ``_extract``, this raw-urlopen path also holds
    a ``BACKGROUND_FETCH`` slot (a no-op when the caller — e.g. the interactive
    expand flow — already holds one), so it can never interleave its two
    requests with a parallel download.
    """
    from yt_dlp.networking.common import Request

    from . import scheduler as _scheduler

    opts = build_ydl_opts(cfg, for_audio=False)
    opts.update({"skip_download": True})
    try:
        with _scheduler.slot(_scheduler.Priority.BACKGROUND_FETCH,
                             f"radio-next {seed_id}"):
            with _SafeSortYoutubeDL(opts) as ydl:
                html = ydl.urlopen(to_watch_url(seed_id)).read().decode(
                    "utf-8", "replace")
                key_m = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', html)
                context = _extract_ytcfg_context(html)
                body = {
                    "context": context or
                    {"client": {"clientName": "WEB",
                                "clientVersion": "2.20260101.00.00"}},
                    "videoId": seed_id,
                    "playlistId": RADIO_PLAYLIST.format(vid=seed_id),
                }
                url = "https://www.youtube.com/youtubei/v1/next?prettyPrint=false"
                if key_m:
                    url += f"&key={key_m.group(1)}"
                req = Request(url, data=json.dumps(body).encode("utf-8"),
                              headers={"content-type": "application/json"})
                data = json.loads(ydl.urlopen(req).read().decode("utf-8", "replace"))
    except Exception as exc:  # network hiccup / page shape change
        logger.warning("radio /next failed for %s: %s", seed_id, exc)
        return []

    return _parse_radio_payload(data, seed_id, limit)


def _parse_radio_payload(data: dict, seed_id: str, limit: int) -> list[Track]:
    """Related-video JSON (innertube ``/next`` response) -> Track list.

    Pure parsing, split out of :func:`_radio_via_next` so every renderer
    generation (modern ``lockupViewModel`` cards, legacy compact/playlist/grid
    renderers) is unit-testable without any network.
    """
    tracks: list[Track] = []
    seen: set[str] = set()

    def _add(vid, title="", artist="", duration=None):
        if not _is_video_id(vid) or vid in seen or vid == seed_id:
            return
        seen.add(vid)
        # Run the SAME canonical artist/title parser as every other ingestion
        # path: split "Artist - Title" titles, fall back to the card's byline
        # artist, and always strip the artist from the persisted title.
        final_artist, clean_title = _parse_artist_title(title, artist)
        tracks.append(Track(id=str(vid), url=to_watch_url(str(vid)),
                            title=clean_title,
                            artist=clean_artist(final_artist) if final_artist else None,
                            source="radio", duration=duration))

    def _walk(obj):
        """Collect related videos from every renderer generation.

        Shapes seen in the wild (all parsed):
          * ``lockupViewModel`` as a single dict (2026+: inside
            ``secondaryResults...itemSectionRenderer.contents``), and as a
            list-valued key in other surfaces;
          * ``compactVideoRenderer`` / ``playlistPanelVideoRenderer`` /
            ``gridVideoRenderer`` as list-valued keys (legacy responses).
        """
        if isinstance(obj, dict):
            lv = obj.get("lockupViewModel")
            if isinstance(lv, dict):
                _add_lockup(lv)
            elif isinstance(lv, list):
                for l in lv:
                    _add_lockup(l)
            # Legacy generations still worth reading (older responses / caches)
            for key, id_field in (
                    ("compactVideoRenderer", "videoId"),
                    ("playlistPanelVideoRenderer", "videoId"),
                    ("gridVideoRenderer", "videoId")):
                val = obj.get(key)
                if isinstance(val, dict):
                    val = [val]
                if isinstance(val, list):
                    for v in val:
                        if not isinstance(v, dict):
                            continue
                        t = v.get("title")
                        if isinstance(t, dict):
                            t = (t.get("simpleText")
                                 or "".join(r.get("text", "")
                                            for r in t.get("runs") or []))
                        byline = v.get("shortBylineText") or {}
                        byline = byline.get("runs") or []
                        artist = byline[0].get("text", "") if byline else ""
                        dur = _parse_duration_str(v.get("lengthText"))
                        _add(v.get(id_field), t, artist, duration=dur)
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, list):
            for v in obj:
                _walk(v)

    def _lockup_byline_candidates(md: dict) -> list[str]:
        """Every byline-ish string a lockup card carries, best-first.

        Modern (2026+) cards put the uploader in
        ``metadata.contentMetadataViewModel.metadataRows[].metadataParts[].text``
        (row 1 = [channel, "1.2M views"], row 2 = the publish date); older cards
        used a flat ``metadata``/``subtitle`` object. Reading only the flat
        shape silently dropped the artist for every modern card.
        """
        out: list[str] = []
        meta = md.get("metadata")
        rows = (((meta or {}).get("contentMetadataViewModel") or {})
                .get("metadataRows")) or []
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                for part in (row.get("metadataParts") or []):
                    if not isinstance(part, dict):
                        continue
                    text = ((part.get("text") or {}).get("content")
                            if isinstance(part.get("text"), dict)
                            else part.get("text"))
                    text = str(text or "").strip()
                    if text:
                        out.append(text)
        for key in ("subtitle", "metadata"):
            sub = md.get(key)
            if isinstance(sub, dict):
                text = sub.get("content")
            elif isinstance(sub, str):
                text = sub
            else:
                text = ""
            text = str(text or "").strip()
            if text:
                out.append(text)
        return out

    def _lockup_subtitle_artist(md: dict) -> str:
        """The artist/channel line of a lockup card, or "" when there is no
        usable byline (mix/playlist descriptors, view counts and dates are
        never trusted as an artist)."""
        for text in _lockup_byline_candidates(md):
            if _looks_like_descriptor(text):
                continue
            if not credits.looks_like_artist(text):
                continue
            return text
        return ""

    def _add_lockup(l: dict):
        """One lockupViewModel -> Track (modern 2026+ related-video shape)."""
        if not isinstance(l, dict):
            return
        vid = l.get("contentId")
        md = (l.get("metadata") or {}).get("lockupMetadataViewModel") or {}
        title = (md.get("title") or {}).get("content") or ""
        artist = _lockup_subtitle_artist(md)
        # A byline that just repeats the title is not an artist.
        if artist and _same_text(artist, title):
            artist = ""
        _add(vid, title, artist, duration=_first_duration_str(l))

    _walk(data)
    return tracks[:limit]


def _tracks_from_entries(entries, seed_id: str) -> list[Track]:
    """Legacy playlist entries -> Track list (seed dropped, artist cleaned)."""
    tracks: list[Track] = []
    for e in entries or []:
        if not e or not _is_video_id(e.get("id")):
            continue
        if str(e["id"]).lower() == str(seed_id).lower():
            continue  # drop the seed itself
        artist, clean_title = extract_track_metadata(e)
        tracks.append(
            Track(
                id=str(e["id"]),
                url=e.get("url") or to_watch_url(str(e["id"])),
                title=clean_title,
                artist=artist,
                source="radio",
                duration=_parse_duration_str(e.get("duration")),
            )
        )
    return tracks


def find_related(seed_values: list[str], cfg: dict, limit: int = 25,
                 max_total: int = 50,
                 on_seed=None) -> list[Track]:
    """Aggregate related music across several seed IDs/URLs, deduped in order.

    ``on_seed(idx, total, video_id)`` is invoked before each valid seed is
    expanded (used to render progress).
    """
    vids = [extract_video_id(v) for v in seed_values]
    vids = [v for v in vids if v]
    total = len(vids)
    seen: set[str] = set()
    ordered: list[Track] = []
    for i, vid in enumerate(vids):
        if on_seed:
            on_seed(i, total, vid)
        for tr in find_radio_for(vid, cfg, limit=limit):
            if tr.id in seen:
                continue
            seen.add(tr.id)
            ordered.append(tr)
            if max_total and len(ordered) >= max_total:
                return ordered
    return ordered


def search(query: str, cfg: dict, count: int = 20) -> list[Track]:
    """Search YouTube for free-text music queries (ytsearch)."""
    if not query.strip():
        return []
    url = f"ytsearch{count}:{query}"
    opts = _flat_opts(cfg)
    info = _extract(url, opts, cfg, warn="search", warn_arg=query)
    if not info:
        return []
    tracks: list[Track] = []
    for e in info.get("entries") or []:
        if not e or not _is_video_id(e.get("id")):
            continue
        artist, clean_title = extract_track_metadata(e)
        tracks.append(
            Track(
                id=str(e["id"]),
                url=e.get("url") or to_watch_url(str(e["id"])),
                title=clean_title,
                artist=artist,
                source="search",
            )
        )
    return tracks


def fetch_track(video_id: str, cfg: dict) -> Track | None:
    """Fetch authoritative (title/artist) metadata for one video id, no download."""
    url = to_watch_url(video_id)
    opts = build_ydl_opts(cfg, for_audio=False)
    opts.update({"skip_download": True, "noplaylist": True})
    info = _extract(url, opts, cfg, warn="fetch_track", warn_arg=video_id)
    if not info:
        return None
    artist, clean_title = extract_track_metadata(info, fallback_title=video_id)
    return Track(
        id=str(info.get("id") or video_id),
        url=info.get("webpage_url") or url,
        title=clean_title,
        artist=artist,
        source="retag",
    )


def read_seed_file(path: str) -> list[str]:
    """Read a list of links/video-ids from a text file, one per line."""
    out: list[str] = []
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if line and not line.startswith("#"):
                out.append(line)
    return out


# JSON serializers were moved to .jsonio (SQLite is the source of truth; JSON is
# an optional interchange/export layer). Re-exported here for back-compat so
# ``finder.write_tracks_json`` / ``finder.read_tracks_json`` keep working.
from .jsonio import read_tracks_json, write_tracks_json  # noqa: E402,F401
