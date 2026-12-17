"""Unit tests for finder, expander, output and ui (no network).

Covers the pure logic these modules own: URL/id parsing, query building,
match picking, expand aggregation/dedup, JSON output shapes and the UI
rendering switches (rich vs minimal LLM output).
"""
import json
import sys

import pytest

from fyp2mp3 import finder as F
from fyp2mp3 import expander as X
from fyp2mp3 import output as O
from fyp2mp3 import ui as U
from fyp2mp3.finder import Track

from steps import case


# --------------------------------------------------------------------------- #
# finder: id / url parsing
# --------------------------------------------------------------------------- #
@case("finder.parse.url-forms",
      "watch / shorts / embed / youtu.be URLs all yield the video id",
      "finder", "positive")
def test_extract_video_id_url_forms():
    cases = {
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s": "dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "https://www.youtube.com/embed/dQw4w9WgXcQ": "dQw4w9WgXcQ",
        "dQw4w9WgXcQ": "dQw4w9WgXcQ",  # bare id
    }
    for url, vid in cases.items():
        assert F.extract_video_id(url) == vid, url


@case("finder.parse.negative",
      "non-URLs / wrong-length ids yield None (never a fabricated id)",
      "finder", "negative")
def test_extract_video_id_negative():
    for bad in ("", None, "https://example.com/watch?v=abc", "short",
                "notan11id!!"):
        assert F.extract_video_id(bad) is None, bad


@case("finder.parse.watch-url",
      "to_watch_url builds a canonical watch URL from an id",
      "finder", "positive")
def test_to_watch_url():
    assert F.to_watch_url("dQw4w9WgXcQ") == \
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@case("finder.parse.playlist-id-rejected",
      "a playlist id (13+ chars, PL...) is not a video reference",
      "finder", "positive", "regression")
def test_playlist_id_rejected():
    # 13-char 'PL...' playlist id that once leaked into the graph
    assert F.extract_video_id("PLCbNWXejLjLc") is None
    assert F.is_video_reference("PLCbNWXejLjLc") is False
    assert F.is_video_reference("dQw4w9WgXcQ") is True


@case("finder.tracks_from_entries.drops-playlist",
      "a playlist entry id never becomes a Track",
      "finder", "positive", "regression")
def test_tracks_from_entries_drops_playlist():
    entries = [
        {"id": "dQw4w9WgXcQ", "title": "video"},
        {"id": "PLCbNWXejLjLc", "title": "playlist"},  # must be dropped
        {"id": "aaaaaaaaaaa", "title": "video2"},
    ]
    out = F._tracks_from_entries(entries, seed_id="zzzzzzzzzzz")
    assert [t.id for t in out] == ["dQw4w9WgXcQ", "aaaaaaaaaaa"]


# --------------------------------------------------------------------------- #
# finder: Track serialization
# --------------------------------------------------------------------------- #
@case("finder.track.to-dict",
      "Track.to_dict carries id/url/title and a cleaned artist",
      "finder", "positive")
def test_track_to_dict():
    t = Track(id="dQw4w9WgXcQ", url="u", title="T", artist="A - Topic")
    d = t.to_dict()
    assert d == {"id": "dQw4w9WgXcQ", "url": "u", "title": "T",
                 "artist": "A", "source": "radio"}


# --------------------------------------------------------------------------- #
# finder: radio JSON parsing (artist recovery from modern lockup cards)
# --------------------------------------------------------------------------- #
def _lockup(vid: str, title: str, rows) -> dict:
    """A modern related-video lockupViewModel (metadataRows carry the byline)."""
    return {
        "contentId": vid,
        "metadata": {"lockupMetadataViewModel": {
            "title": {"content": title},
            "metadata": {"contentMetadataViewModel": {"metadataRows": rows}},
        }},
    }


def _rows(*parts) -> dict:
    return {"metadataParts": [{"text": {"content": p}} for p in parts]}


@case("finder.radio.lockup-byline",
      "the uploader/channel of a modern lockup card is read from metadataRows "
      "(the shape that silently produced artist-less nodes)",
      "finder", "positive", "regression")
def test_radio_lockup_byline():
    payload = {"secondaryResults": {"itemSectionRenderer": {"contents": [
        {"lockupViewModel": _lockup("dQw4w9WgXcQ", "Personal", [
            _rows("Some Artist", "1.2M views"),
            _rows("Mar 12, 2024"),
        ])},
    ]}}}
    tracks = F._parse_radio_payload(payload, "seedvideo1", 10)
    assert [t.id for t in tracks] == ["dQw4w9WgXcQ"]
    assert tracks[0].artist == "Some Artist"
    assert tracks[0].title == "Personal"


@case("finder.radio.lockup-byline-filters",
      "view counts, dates, descriptors and title-echoes are never artists",
      "finder", "negative")
def test_radio_lockup_byline_filters():
    payload = {"contents": [
        {"lockupViewModel": _lockup("aaaaaaaaaaa", "Trap House", [
            _rows("outsider house mix", "12K views")])},
        {"lockupViewModel": _lockup("bbbbbbbbbbb", "Sunflower", [
            _rows("Sunflower", "5M views")])},
        {"lockupViewModel": _lockup("ccccccccccc", "2:55", [
            _rows("Mar 12, 2024")])},
    ]}
    tracks = {t.id: t for t in F._parse_radio_payload(payload, "seedvideo1", 10)}
    assert tracks["aaaaaaaaaaa"].artist is None
    assert tracks["bbbbbbbbbbb"].artist is None       # byline == title
    assert tracks["ccccccccccc"].artist is None       # date row only


@case("finder.metadata.description-credits",
      "description credits / official channels fill the artist a title-only "
      "pull left empty",
      "finder", "positive")
def test_description_credit_artist():
    # Machine-generated credits from a licensed upload.
    artist, title = F.extract_track_metadata({
        "title": "Personal",
        "description": "Provided to YouTube by Sony Music\n\nPersonal · Real "
                       "Artist\n\n℗ 2024 Sony",
    })
    assert (artist, title) == ("Real Artist", "Personal")
    # No description -> an official (VEVO) channel still resolves it.
    artist, title = F.extract_track_metadata(
        {"title": "Personal", "channel": "RealArtistVEVO"})
    assert (artist, title) == ("Real Artist", "Personal")
    # A repost channel is never used, and nothing is invented.
    assert F.extract_track_metadata(
        {"title": "Personal", "channel": "Random Reposts"}) == (None, "Personal")


# --------------------------------------------------------------------------- #
# finder: radio-card duration extraction (feeds the max-length filter)
# --------------------------------------------------------------------------- #
def _lockup_with_duration(text: str) -> dict:
    """A minimal 2026+ lockupViewModel with a thumbnail duration overlay."""
    return {
        "contentImage": {"thumbnailViewModel": {"image": {"sources": []},
                                                "overlays": [
            {"thumbnailBottomOverlayViewModel": {"badges": [
                {"thumbnailBadgeViewModel": {"text": text}}]}}]}},
        "contentId": "dQw4w9WgXcQ",
        "metadata": {"lockupMetadataViewModel": {"title": {
            "content": "Some Song"}}},
    }


@case("finder.duration.lockup-overlay",
      "modern lockupViewModel thumbnail overlay badge text (\"4:04\") is "
      "parsed — the shape that broke the max-length filter",
      "finder", "positive", "regression")
def test_first_duration_lockup_overlay():
    assert F._first_duration_str(_lockup_with_duration("4:04")) == 244
    assert F._first_duration_str(_lockup_with_duration("1:00:00")) == 3600


@case("finder.duration.legacy-lengthtext",
      "legacy compactVideoRenderer lengthText (runs list) still parses",
      "finder", "positive", "regression")
def test_first_duration_legacy_length_text():
    legacy = {"lengthText": {"runs": [{"text": "3:24"}]}, "thumbnail": {}}
    assert F._first_duration_str(legacy) == 204


@case("finder.duration.missing-or-noise",
      "no duration-shaped text -> None (the filter then does not discard)",
      "finder", "positive")
def test_first_duration_none():
    assert F._first_duration_str(_lockup_with_duration("CC")) is None
    assert F._first_duration_str({"contentId": "x", "metadata": {}}) is None
    assert F._first_duration_str(None) is None
    assert F._first_duration_str("4:04") is None     # bare string is no card


@case("finder.duration.badge-before-title",
      "the thumbnail badge (document-first) wins over a duration-shaped title",
      "finder", "positive", "regression")
def test_first_duration_badge_before_title():
    card = _lockup_with_duration("3:30")
    card["metadata"]["lockupMetadataViewModel"]["title"]["content"] = "4:20"
    assert F._first_duration_str(card) == 210          # 3:30, not the title


@case("finder.metadata.split-artist-title",
      "Artist - Title strings split into clean artist/title; mixes don't",
      "finder", "positive")
def test_split_artist_title():
    # Valid splits across dash / en-dash / em-dash / bullet delimiters.
    assert F.split_artist_title("Lovi - Will we be okay?") == \
        ("Lovi", "Will we be okay?")
    assert F.split_artist_title("Mr.Kitty - After Dark") == \
        ("Mr.Kitty", "After Dark")
    assert F.split_artist_title("UdieNnx \u2013 STRUCT (Slowed + Extended)") == \
        ("UdieNnx", "STRUCT (Slowed + Extended)")
    assert F.split_artist_title("Mr.Kitty \u2022 After Dark") == \
        ("Mr.Kitty", "After Dark")
    # Multi-dash titles split on the FIRST delimiter only.
    assert F.split_artist_title(
        "wiv - i love u. - slowed + reverb [1 Hour Loop]") == \
        ("wiv", "i love u. - slowed + reverb [1 Hour Loop]")
    # Pipes/slashes survive inside the title when a clean artist delimiter exists.
    assert F.split_artist_title(
        "ByErik \u30ab - desolate (Slowed) | [ 1 Hour Version ]") == \
        ("ByErik \u30ab", "desolate (Slowed) | [ 1 Hour Version ]")


@case("finder.metadata.no-false-split",
      "mixes/playlists with |, \u239f or // are never split into bogus artists",
      "finder", "positive")
def test_split_artist_title_guardrails():
    keep = [
        "I outniched you \u239f outsider house mix",
        "I\u2019ll share my headphones with you \u239fOutsider House Mix",
        "Bye Bye | Alatre Remix | Slowed",
        "ANGELCORE.wav // playlist (vol. 3.5) [SLOWED edition] #angelcore",
        "angelcore mix // Blade of Light (Vol. 18)",
        "angelcore mix #3 \u2661 | \u044d\u043d\u0434\u0436\u0435\u043b\u043a\u043e\u0440",
        # asymmetric dash (ambiguous order) is deliberately NOT split
        "AEROTHEWORLD- yaego, wzrdd (slowed)",
    ]
    for title in keep:
        artist, out_title = F.split_artist_title(title)
        assert artist is None, title
        assert out_title == title, title


@case("finder.metadata.extract-from-info",
      "extract_track_metadata prefers structured tags; never generic uploaders",
      "finder", "positive")
def test_extract_track_metadata():
    # 1. structured artist + track win.
    assert F.extract_track_metadata(
        {"title": "Mr.Kitty - After Dark", "track": "After Dark",
         "artist": "Mr.Kitty", "uploader": "Mr.Kitty - Topic"}) == \
        ("Mr.Kitty", "After Dark")
    # 2. artists list.
    assert F.extract_track_metadata(
        {"title": "X", "artists": ["Adele"], "track": "Hello"}) == \
        ("Adele", "Hello")
    # 3. no structured artist -> split from the title.
    assert F.extract_track_metadata(
        {"title": "wiv - i love u. - slowed + reverb [1 Hour Loop]",
         "uploader": "random channel"}) == \
        ("wiv", "i love u. - slowed + reverb [1 Hour Loop]")
    # 4. auto-generated Topic channel is the ONLY acceptable channel fallback.
    assert F.extract_track_metadata(
        {"title": "Black Beatles", "uploader": "Rae Sremmurd - Topic"}) == \
        ("Rae Sremmurd", "Black Beatles")
    # 5. generic (non-Topic) uploader/channel is NEVER used as an artist.
    assert F.extract_track_metadata(
        {"title": "Lucid Mirage", "uploader": "slowed + reverb",
         "channel": "slowed + reverb"}) == (None, "Lucid Mirage")
    # 6. completely unresolvable -> artist None, full title preserved.
    assert F.extract_track_metadata({"title": "ARMAS DEL ALMA"}) == \
        (None, "ARMAS DEL ALMA")


@case("finder.metadata.strip-artist-from-title",
      "the extracted artist is always stripped out of the persisted title",
      "finder", "positive")
def test_extract_strips_artist_from_title():
    # Even when yt-dlp's structured `track` equals the full "Artist - Title"
    # string, the artist must be removed so title stores only the track name.
    assert F.extract_track_metadata(
        {"title": "Mr.Kitty - After Dark", "artist": "Mr.Kitty",
         "track": "Mr.Kitty - After Dark"}) == ("Mr.Kitty", "After Dark")
    # Structured artist + clean track.
    assert F.extract_track_metadata(
        {"title": "Mr.Kitty - After Dark", "artist": "Mr.Kitty",
         "track": "After Dark"}) == ("Mr.Kitty", "After Dark")
    # Topic-channel fallback must also strip the artist from the title.
    assert F.extract_track_metadata(
        {"title": "Black Beatles", "uploader": "Rae Sremmurd - Topic"}) == \
        ("Rae Sremmurd", "Black Beatles")
    # A byline/secondary artist passed alongside a bare song title is kept, and
    # the title stays the clean track name.
    assert F._parse_artist_title("After Dark", "Mr.Kitty") == \
        ("Mr.Kitty", "After Dark")
    assert F._parse_artist_title("wiv - i love u. - slowed + reverb [1 Hour Loop]") == \
        ("wiv", "i love u. - slowed + reverb [1 Hour Loop]")


@case("finder.metadata.normalize-at-save",
      "persistence-time normalization splits raw pull titles, never re-parses clean ones",
      "finder", "positive")
def test_normalize_track_meta():
    # Raw pull title + empty artist -> split at save time.
    assert F.normalize_track_meta("Платина - Бандана", None) == \
        ("Платина", "Бандана")
    assert F.normalize_track_meta("Платина - Бандана", "") == \
        ("Платина", "Бандана")
    # Already clean (artist set) is passed through untouched.
    assert F.normalize_track_meta("Бандана", "Платина") == \
        ("Платина", "Бандана")
    # A dash inside a title with a real artist is never double-parsed.
    assert F.normalize_track_meta("Part 1 - Part 2", "SomeArtist") == \
        ("SomeArtist", "Part 1 - Part 2")
    # No delimiter / mix -> artist stays None, title untouched.
    assert F.normalize_track_meta("Групи", None) == (None, "Групи")
    assert F.normalize_track_meta(
        "ANGELCORE.wav // playlist (vol. 4)", None) == \
        (None, "ANGELCORE.wav // playlist (vol. 4)")


@case("finder.metadata.featured-artists",
      "featured artists are extracted and appended; noise tags are stripped",
      "finder", "positive")
def test_featured_artist_extraction():
    # Bracket/paren + inline feature credits, with YouTube noise tags.
    assert F._finalize_metadata(
        "Track Name (feat. Artist B) [Official Video]", "Main Artist") == \
        ("Main Artist feat. Artist B", "Track Name")
    assert F._finalize_metadata(
        "Track [ft. Artist B] (Official Audio)", "Main Artist") == \
        ("Main Artist feat. Artist B", "Track")
    assert F._finalize_metadata(
        "Track (with Artist B) (Official)", "Main Artist") == \
        ("Main Artist feat. Artist B", "Track")
    assert F._finalize_metadata(
        "Track Name feat. Artist B", "Main Artist") == \
        ("Main Artist feat. Artist B", "Track Name")
    # Noise-only title.
    assert F._finalize_metadata(
        "Track (Official Music Video)", "Main Artist") == ("Main Artist", "Track")
    # Artist - Title split carries the feature through.
    assert F._parse_artist_title(
        "Платина - Бетховен (feat. Scally Milano)") == \
        ("Платина feat. Scally Milano", "Бетховен")


@case("finder.metadata.featured-false-positives",
      "legit 'with' titles are not split; noise tags leave real names intact",
      "finder", "negative")
def test_featured_false_positives():
    # "With You" / "Dance With Me" are real titles, not feature credits.
    assert F._finalize_metadata("With You", None) == (None, "With You")
    assert F._finalize_metadata("Dance With Me", "Somebody") == \
        ("Somebody", "Dance With Me")
    # A standalone "f." inside a word is not a feature marker.
    assert F._finalize_metadata("Coffee Shop", "A") == ("A", "Coffee Shop")


@case("finder.metadata.duplicate-key",
      "Official Video / Audio of the same song normalize to one key",
      "finder", "positive")
def test_normalized_duplicate_key():
    assert F.normalized_track_key("Track (Official Video)", "Main") == \
        F.normalized_track_key("Track (Official Audio)", "Main")
    assert F.normalized_track_key("Track [Official Lyric Video]", "Main") == \
        F.normalized_track_key("Track (Visualizer)", "Main")
    # Different songs differ.
    assert F.normalized_track_key("Track (Official Audio)", "Main") != \
        F.normalized_track_key("Other", "Main")


@case("finder.metadata.descriptor-filter",
      "mix/playlist/version subtitles are never treated as artists",
      "finder", "positive")
def test_descriptor_filter():
    for desc in ("outsider house mix", "repost", "slowed + reverb", "playlist",
                 "edition"):
        assert F._looks_like_descriptor(desc), desc
    for artist in ("Mr.Kitty", "LONOWN", "Rae Sremmurd", "UdieNnx"):
        assert not F._looks_like_descriptor(artist), artist


# --------------------------------------------------------------------------- #
# finder: query building (used by retag)
# --------------------------------------------------------------------------- #
@case("finder.query.from-filename",
      "a filename stem becomes a clean search query (years/trailing (...) dropped)",
      "finder", "positive")
def test_query_from_filename():
    from fyp2mp3.retagger import _query_from_file
    assert _query_from_file("Artist_-_Title [2020].mp3") == "Artist - Title"
    assert _query_from_file("Just A Song (Official Video).mp3") == "Just A Song"
    assert _query_from_file("Plain.mp3") == "Plain"


@case("finder.query.from-tags",
      "the tag query joins title + artist and skips missing parts",
      "finder", "positive")
def test_query_from_tags():
    from fyp2mp3.retagger import _query_from_tags
    assert _query_from_tags({"title": "T", "artist": "A"}) == "T A"
    assert _query_from_tags({"title": "T"}) == "T"
    assert _query_from_tags({}) == ""


# --------------------------------------------------------------------------- #
# finder: match picking
# --------------------------------------------------------------------------- #
@case("finder.pick.exact-substring",
      "a candidate whose title contains the query is an exact match",
      "finder", "positive")
def test_pick_match_exact():
    cands = [Track(id="1", url="u", title="Totally Different"),
             Track(id="2", url="u", title="The Song Name (Extended)")]
    tr, exact = _pick("song name", cands)
    assert tr.id == "2" and exact is True


@case("finder.pick.best-guess-fallback",
      "no title overlap -> the first candidate is a best guess (not exact)",
      "finder", "positive")
def test_pick_match_best_guess():
    cands = [Track(id="9", url="u", title="Whatever"),
             Track(id="8", url="u", title="Else")]
    tr, exact = _pick("unrelated query", cands)
    assert tr.id == "9" and exact is False


@case("finder.pick.empty",
      "no candidates -> (None, False): the caller reports no_match",
      "finder", "negative")
def test_pick_match_empty():
    from fyp2mp3.retagger import _pick_match
    assert _pick_match("q", []) == (None, False)


def _pick(query, cands):
    from fyp2mp3.retagger import _pick_match
    return _pick_match(query, cands)


# --------------------------------------------------------------------------- #
# finder: read_tracks_json / read_seed_file
# --------------------------------------------------------------------------- #
@case("finder.jsonio.tracks-json",
      "read_tracks_json parses a list and tolerates {'tracks': [...]}",
      "finder", "positive")
def test_read_tracks_json(tmp_path):
    tracks = [{"id": "a", "url": "ua", "title": "A", "artist": "x"},
              {"id": "b", "url": "ub", "title": "B"}]
    p = tmp_path / "t.json"
    p.write_text(json.dumps(tracks), encoding="utf-8")
    out = F.read_tracks_json(str(p))
    assert [t["id"] for t in out] == ["a", "b"]
    assert out[0]["source"] == "direct"  # default applied

    p2 = tmp_path / "w.json"
    p2.write_text(json.dumps({"tracks": tracks}), encoding="utf-8")
    assert [t["id"] for t in F.read_tracks_json(str(p2))] == ["a", "b"]


@case("finder.jsonio.dirty-rows",
      "non-dict rows and fully-empty tracks are dropped, extra keys kept",
      "finder", "negative")
def test_read_tracks_json_dirty_rows(tmp_path):
    payload = ["junk", {}, {"title": "only title"}, {"id": "keep", "x": 1}]
    p = tmp_path / "d.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    out = F.read_tracks_json(str(p))
    assert [t["id"] or t["title"] for t in out] == ["only title", "keep"]
    assert out[-1]["x"] == 1  # arbitrary extra keys pass through


@case("finder.jsonio.seed-file",
      "read_seed_file skips blanks and #comments",
      "finder", "positive")
def test_read_seed_file(tmp_path):
    p = tmp_path / "seeds.txt"
    p.write_text("dQw4w9WgXcQ\n\n# comment\nhttps://youtu.be/aaaaaaaaaaa\n",
                 encoding="utf-8")
    assert F.read_seed_file(str(p)) == ["dQw4w9WgXcQ",
                                        "https://youtu.be/aaaaaaaaaaa"]


@case("finder.jsonio.write-roundtrip",
      "write_tracks_json -> read_tracks_json preserves every field",
      "finder", "positive")
def test_tracks_json_roundtrip(tmp_path):
    tracks = [Track(id="aaaaaaaaaaa", url="https://youtu.be/aaaaaaaaaaa",
                    title="T", artist="A - Topic", source="radio")]
    p = tmp_path / "w.json"
    F.write_tracks_json(tracks, str(p))
    out = F.read_tracks_json(str(p))
    assert out == [{"id": "aaaaaaaaaaa",
                    "url": "https://youtu.be/aaaaaaaaaaa",
                    "title": "T", "artist": "A", "source": "radio"}]


# --------------------------------------------------------------------------- #
# expander
# --------------------------------------------------------------------------- #
@case("expander.seeds-and-dedupe",
      "expand_folder seeds from embedded ids, dedupes, drops already-owned",
      "expander", "positive")
def test_expand_folder_aggregation(tmp_path, monkeypatch):
    # Two files: one with an embedded id, one without.
    from fyp2mp3 import metadata as M
    sub = tmp_path / "lib"
    sub.mkdir()
    f1 = sub / "a.mp3"
    f1.write_bytes(b"id3")
    f2 = sub / "b.mp3"
    f2.write_bytes(b"id3")

    real_scan = M.scan_folder
    def fake_scan(folder):
        return [
            {"path": str(f1), "name": "a.mp3", "meta": {"id": "aaaaaaaaaaa"}, "has_id": True},
            {"path": str(f2), "name": "b.mp3", "meta": None, "has_id": False},
        ]
    monkeypatch.setattr(X, "scan_folder", fake_scan)

    def fake_find_related(seeds, cfg, limit=10, max_total=50, on_seed=None):
        assert seeds == ["aaaaaaaaaaa"]  # the id-less file was skipped
        out = [Track(id="aaaaaaaaaaa", url="u", title="self"),   # already owned
               Track(id="bbbbbbbbbbb", url="u", title="new"),
               Track(id="ccccccccccc", url="u", title="new2")]
        for i, s in enumerate(seeds):
            if on_seed:
                on_seed(i, len(seeds), s)
        return out

    monkeypatch.setattr(X, "find_related", fake_find_related)
    res = X.expand_folder(str(sub), {}, per_seed=5, max_total=10)
    assert res.scanned == 2
    assert res.seeds == 1
    assert res.skipped_no_id == ["b.mp3"]
    assert [t.id for t in res.candidates] == ["bbbbbbbbbbb", "ccccccccccc"]
    assert res.already_downloaded == 1
    assert res.summary()["new_candidates"] == 2


@case("expander.no-seeds",
      "a folder with no embedded ids yields zero seeds and no candidates",
      "expander", "negative")
def test_expand_folder_no_seeds(tmp_path, monkeypatch):
    monkeypatch.setattr(X, "scan_folder", lambda folder: [])
    res = X.expand_folder(str(tmp_path), {})
    assert res.scanned == 0 and res.seeds == 0 and res.candidates == []


@case("expander.summary-shape",
      "ExpandResult.summary() reports counts + sorted candidate sources",
      "expander", "positive")
def test_expand_summary_shape():
    r = X.ExpandResult(scanned=3, seeds=2, skipped_no_id=["x"],
                       already_downloaded=1,
                       candidates=[Track(id="1", url="u", title="a", source="radio"),
                                   Track(id="2", url="u", title="b", source="search")])
    s = r.summary()
    assert s == {"scanned": 3, "seeds": 2, "skipped_no_id": ["x"],
                 "already_downloaded": 1, "new_candidates": 2,
                 "sources": ["radio", "search"]}


# --------------------------------------------------------------------------- #
# output
# --------------------------------------------------------------------------- #
@case("output.json-shapes",
      "tracks_to_json / print_json emit indented, unicode-preserving JSON",
      "output", "positive")
def test_output_json(capsys):
    tracks = [Track(id="aaaaaaaaaaa", url="u", title="Тайтл", artist="A")]
    js = O.tracks_to_json(tracks)
    assert "Тайтл" in js  # ensure_ascii=False
    data = json.loads(js)
    assert data[0]["id"] == "aaaaaaaaaaa"

    O.print_json({"k": "v"})
    assert json.loads(capsys.readouterr().out) == {"k": "v"}


@case("output.track-list",
      "print_track_list numbers entries and shows the URL",
      "output", "positive")
def test_print_track_list(capsys):
    O.print_track_list([Track(id="1", url="http://x", title="T", artist="A")])
    out = capsys.readouterr().out
    assert "1." in out and "T - A" in out and "http://x" in out


# --------------------------------------------------------------------------- #
# ui
# --------------------------------------------------------------------------- #
@case("ui.color-off-when-disabled",
      "paint() is identity when the UI is disabled (no ANSI anywhere)",
      "ui", "positive")
def test_paint_disabled(monkeypatch):
    monkeypatch.setattr(U, "ENABLED", False)
    assert U.red(__import__("sys").stdout, "boom") == "boom"


@case("ui.color-off-no-color-env",
      "NO_COLOR / TERM=dumb suppress color even when enabled",
      "ui", "positive")
def test_paint_no_color(monkeypatch):
    monkeypatch.setattr(U, "ENABLED", True)
    monkeypatch.setenv("NO_COLOR", "1")
    assert U.red(__import__("sys").stdout, "boom") == "boom"


@case("ui.progress-non-tty-noop",
      "Progress on a non-TTY stream renders nothing (LLM-safe)",
      "ui", "positive")
def test_progress_non_tty(capsys, monkeypatch):
    import io, sys
    out = io.StringIO()
    out.isatty = lambda: False
    with U.Progress(10, label="t", out=out) as bar:
        bar.update(5)
    assert out.getvalue() == ""


@case("ui.progress-tty-renders",
      "Progress on a TTY renders in-place lines and finalizes with a newline",
      "ui", "positive")
def test_progress_tty():
    import io
    out = io.StringIO()
    out.isatty = lambda: True
    with U.Progress(2, label="t", out=out) as bar:
        bar.update(1)
        bar.update(2)
    text = out.getvalue()
    assert "1/2" in text and "2/2" in text
    assert text.endswith("\n")


@case("ui.lazy-progress",
      "lazy_progress creates the bar on first tick and closes cleanly",
      "ui", "positive")
def test_lazy_progress():
    import io
    out = io.StringIO()
    out.isatty = lambda: True
    cb, close = U.lazy_progress("find", out=out)
    cb(0, 3, "msg")
    cb(1, 3, "msg2")
    close()
    assert "1/3" in out.getvalue() and "2/3" in out.getvalue()


@case("ui.minimal-download-report",
      "the ENABLED=False download report stays plain, one line per item",
      "ui", "positive", "regression")
def test_minimal_report(capsys, monkeypatch):
    from fyp2mp3.downloader import DownloadResult
    monkeypatch.setattr(U, "ENABLED", False)
    rs = [DownloadResult(url="u1", okay=True, files=["/a.mp3"]),
          DownloadResult(url="u2", okay=False, error="boom")]
    U.print_fancy_report(rs, sys.stdout, attempts=[1, 1])
    out = capsys.readouterr().out
    assert "Downloaded: 1/2" in out
    assert "OK" in out and "FAIL" in out and "boom" in out


@case("ui.fancy-download-report",
      "the rich report separates success / skipped / failed sections",
      "ui", "positive")
def test_fancy_report_sections(capsys, monkeypatch):
    from fyp2mp3.downloader import DownloadResult
    monkeypatch.setattr(U, "ENABLED", True)
    rs = [DownloadResult(url="u1", okay=True, files=["/a.mp3"]),
          DownloadResult(url="u2", okay=False, skipped=True, error="gone"),
          DownloadResult(url="u3", okay=False, error="403")]
    U.print_fancy_report(rs, sys.stdout, attempts=[1, 1, 2])
    out = capsys.readouterr().out
    assert "DOWNLOAD REPORT" in out
    assert "SKIPPED" in out and "FAILED" in out
    assert "(try 2)" in out  # the attempts marker is surfaced
