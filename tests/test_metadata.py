"""Unit tests for the MP3 metadata layer (metadata.py).

Pure read/write tests over real (tiny, synthetic) MP3 files in tmp_path —
no mocks, no network. Pins the ID3 round-trips every other module relies on:
standard tags, the machine-readable fyp2mp3 frame, artwork, ID3v2.3
normalization and the legacy "ytmp3" -> "fyp2mp3" frame migration.
"""
import pytest

from fyp2mp3 import metadata as M

from steps import case


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def make_mp3(tmp_path, name="song.mp3", with_tags=False) -> str:
    """A minimal valid MP3 (silence) at tmp_path/name.

    with_tags=True pre-embeds title/artist so read tests have something to
    find; the raw bytes are a few MPEG audio frames copied from the repo's
    synthetic test fixture so mutagen can open it.
    """
    from mutagen.id3 import ID3, TIT2, TPE1
    import shutil

    src = None
    from pathlib import Path as _P
    fixture = _P(__file__).parent / "test_data" / "init" / "Gucci Mane - Trap House.mp3"
    dest = tmp_path / name
    if fixture.is_file():
        shutil.copy2(fixture, dest)
        # Strip everything so tests start from a pristine, tagless file.
        try:
            ID3(str(dest)).delete(str(dest))
        except Exception:
            pass  # no tag present at all -> already pristine
    else:
        dest.write_bytes(b"\xff\xfb\x90\x64" + b"\x00" * 256)  # not a real mp3
    if with_tags:
        audio = ID3()
        audio.add(TIT2(encoding=3, text=["Existing Title"]))
        audio.add(TPE1(encoding=3, text=["Existing Artist"]))
        audio.save(str(dest), v2_version=3)
    return str(dest)


META = {
    "id": "dQw4w9WgXcQ",
    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "title": "Never Gonna Give You Up",
    "artist": "Rick Astley - Topic",
    "album": "yt-dlp · direct",
    "genre": "Pop",
    "source": "direct",
}


# --------------------------------------------------------------------------- #
# filename id extraction
# --------------------------------------------------------------------------- #
@case("metadata.filename-id.brackets",
      "the trailing [VIDEO_ID] of a yt-dlp filename is extracted",
      "metadata", "positive")
def test_extract_id_from_bracketed_filename(tmp_path):
    assert M.extract_id_from_filename("POISON GIRL [ARiCecTP048].mp3") == "ARiCecTP048"
    assert M.extract_id_from_filename("naive [x].mp3") is None  # too short


@case("metadata.filename-id.bare",
      "a bare 11-char id in the stem is found as a loose fallback",
      "metadata", "positive")
def test_extract_id_from_bare_stem(tmp_path):
    assert M.extract_id_from_filename("ARiCecTP048.mp3") == "ARiCecTP048"


@case("metadata.filename-id.negative",
      "no id in the filename yields None (never a fabricated id)",
      "metadata", "negative")
def test_extract_id_none_cases():
    assert M.extract_id_from_filename("") is None
    assert M.extract_id_from_filename("just a song name.mp3") is None
    assert M.extract_id_from_filename("short [abc].mp3") is None


# --------------------------------------------------------------------------- #
# artist cleaning
# --------------------------------------------------------------------------- #
@case("metadata.artist.topic-suffix",
      "'Artist - Topic' is stripped to the bare artist name",
      "metadata", "positive")
def test_clean_artist_strips_topic():
    assert M.clean_artist("Rick Astley - Topic") == "Rick Astley"
    assert M.clean_artist("Rick Astley") == "Rick Astley"


@case("metadata.artist.edge-cases",
      "non-strings, empty strings and a bare '- Topic' never crash",
      "metadata", "negative")
def test_clean_artist_edge_cases():
    assert M.clean_artist(None) == ""
    assert M.clean_artist(123) == ""
    assert M.clean_artist("") == ""
    assert M.clean_artist("   ") == ""
    # A bare suffix would strip to empty; must stay intact instead.
    assert M.clean_artist("- Topic") == "- Topic"


# --------------------------------------------------------------------------- #
# embed / read round-trip
# --------------------------------------------------------------------------- #
@case("metadata.roundtrip.full",
      "embed -> read_all returns standard tags + the fyp2mp3 frame",
      "metadata", "positive")
def test_embed_and_read_roundtrip(tmp_path):
    fp = make_mp3(tmp_path, with_tags=True)
    assert M.embed(fp, META) is True

    rec = M.read_all(fp)
    assert rec["title"] == META["title"]
    # The "- Topic" suffix is cleaned on BOTH the standard tag and the frame.
    assert rec["artist"] == "Rick Astley"
    assert rec["album"] == META["album"]
    assert rec["genre"] == META["genre"]
    emb = rec["fyp2mp3"]
    assert emb["id"] == META["id"]
    assert emb["artist"] == "Rick Astley"  # cleaned in the frame too
    assert emb["source"] == "direct"


@case("metadata.roundtrip.preserve-standard",
      "embed(preserve_standard=True) only writes the fyp2mp3 frame",
      "metadata", "positive", "preserve-tags")
def test_embed_preserve_standard(tmp_path):
    fp = make_mp3(tmp_path, with_tags=True)
    before = M.read_standard(fp)
    assert M.embed(fp, META, preserve_standard=True) is True

    after = M.read_standard(fp)
    assert after["title"] == before["title"]  # untouched
    assert after["artist"] == before["artist"]
    emb = M.read_embedded(fp)
    assert emb["id"] == META["id"]  # machine frame still written


@case("metadata.roundtrip.reembed-clears-old",
      "re-embedding replaces the old frame (no duplicate TXXX)",
      "metadata", "positive")
def test_reembed_replaces_frame(tmp_path):
    fp = make_mp3(tmp_path)
    M.embed(fp, META)
    M.embed(fp, dict(META, title="Updated"))
    rec = M.read_all(fp)
    assert rec["title"] == "Updated"
    # exactly one fyp2mp3 TXXX frame
    frames = [k for k in M.ID3(fp).keys() if k.startswith("TXXX:fyp2mp3")]
    assert len(frames) == 1


@case("metadata.legacy.migration",
      "a legacy 'ytmp3' TXXX frame is still READ as the embedded payload",
      "metadata", "positive", "regression")
def test_legacy_ytmp3_frame_is_read(tmp_path):
    from mutagen.id3 import TXXX
    fp = make_mp3(tmp_path)
    import json
    audio = M.ID3()
    audio.add(TXXX(encoding=3, desc="ytmp3",
                   text=[json.dumps({"id": "legacyID00001"})]))
    audio.save(fp, v2_version=3)
    emb = M.read_embedded(fp)
    assert emb and emb["id"] == "legacyID00001"
    # A fresh embed migrates the frame to the new descriptor.
    M.embed(fp, META)
    keys = list(M.ID3(fp).keys())
    assert any(k.startswith("TXXX:fyp2mp3") for k in keys)
    assert not any(k.startswith("TXXX:ytmp3") for k in keys)


@case("metadata.legacy.corrupt-json",
      "a corrupt fyp2mp3 JSON payload reads as None, never a crash",
      "metadata", "negative")
def test_corrupt_embedded_json_is_none(tmp_path):
    from mutagen.id3 import TXXX
    fp = make_mp3(tmp_path)
    audio = M.ID3()
    audio.add(TXXX(encoding=3, desc="fyp2mp3", text=["{not json!"]))
    audio.save(fp, v2_version=3)
    assert M.read_embedded(fp) is None


# --------------------------------------------------------------------------- #
# artwork
# --------------------------------------------------------------------------- #
FAKE_JPEG = b"\xff\xd8\xff\xe0" + b"JFIF-artwork" * 8


@case("metadata.artwork.roundtrip",
      "embed_artwork -> read_artwork returns the same bytes",
      "metadata", "positive", "artwork")
def test_artwork_roundtrip(tmp_path):
    fp = make_mp3(tmp_path)
    assert M.embed_artwork(fp, FAKE_JPEG) is True
    art = M.read_artwork(fp)
    assert art == FAKE_JPEG


@case("metadata.artwork.replaces",
      "re-embedding artwork replaces the old APIC (no duplicates)",
      "metadata", "positive", "artwork")
def test_artwork_replaces(tmp_path):
    fp = make_mp3(tmp_path)
    M.embed_artwork(fp, FAKE_JPEG)
    newer = b"\xff\xd8\xff\xe0" + b"new-art" * 8
    M.embed_artwork(fp, newer)
    assert M.read_artwork(fp) == newer
    apics = [k for k in M.ID3(fp).keys() if k.startswith("APIC")]
    assert len(apics) == 1


@case("metadata.artwork.read-all-reports-size",
      "read_all surfaces artwork as a '<N> bytes' string",
      "metadata", "positive", "artwork")
def test_read_all_reports_artwork_size(tmp_path):
    fp = make_mp3(tmp_path)
    M.embed_artwork(fp, FAKE_JPEG)
    rec = M.read_all(fp)
    assert rec["artwork"] == f"{len(FAKE_JPEG)} bytes"


@case("metadata.artwork.empty-desc",
      "the APIC frame has an EMPTY description (gstreamer compat)",
      "metadata", "positive", "artwork", "regression")
def test_apic_desc_is_empty(tmp_path):
    fp = make_mp3(tmp_path)
    M.embed_artwork(fp, FAKE_JPEG)
    for key, frame in M.ID3(fp).items():
        if isinstance(frame, M.APIC):
            assert frame.desc == ""
            assert frame.type == 3  # front cover


# --------------------------------------------------------------------------- #
# ID3 version normalization
# --------------------------------------------------------------------------- #
@case("metadata.id3version.normalize-to-23",
      "a v2.4 tag is re-saved as v2.3 (player artwork compatibility)",
      "metadata", "positive")
def test_normalize_tag_version(tmp_path):
    fp = make_mp3(tmp_path)
    M.embed(fp, META)
    # Force a v2.4 save.
    audio = M.ID3(fp)
    audio.save(fp, v2_version=4)
    # mutagen reports (2, minor, rev): the SUB-version is the minor field.
    assert M.get_id3_version(fp)[:2] == (2, 4)

    assert M.normalize_tag_version(fp, 3) is True
    assert M.get_id3_version(fp)[:2] == (2, 3)
    # Content survives the re-save.
    assert M.read_embedded(fp)["id"] == META["id"]


@case("metadata.id3version.noop-when-current",
      "normalizing an already-v2.3 file is a successful no-op",
      "metadata", "positive", "regression")
def test_normalize_noop(tmp_path):
    fp = make_mp3(tmp_path)
    M.embed(fp, META)  # saves as v2.3
    before = M.read_all(fp)
    assert M.normalize_tag_version(fp, 3) is True
    assert M.read_all(fp) == before  # nothing changed


# --------------------------------------------------------------------------- #
# negative / robustness
# --------------------------------------------------------------------------- #
@case("metadata.negative.missing-file",
      "reads on a missing file return empty/None, never raise",
      "metadata", "negative")
def test_reads_on_missing_file(tmp_path):
    missing = str(tmp_path / "nope.mp3")
    assert M.read_all(missing) == {}
    assert M.read_standard(missing) == {}
    assert M.read_embedded(missing) is None
    assert M.read_artwork(missing) is None
    assert M.get_id3_version(missing) is None


@case("metadata.negative.embed-missing-file",
      "embedding into a missing file returns False (logged, not raised)",
      "metadata", "negative")
def test_embed_missing_file(tmp_path):
    missing = str(tmp_path / "nope.mp3")
    assert M.embed(missing, META) is False
    assert M.embed_artwork(missing, FAKE_JPEG) is False


@case("metadata.scan-folder",
      "scan_folder finds mp3s recursively and reports has_id per file",
      "metadata", "positive")
def test_scan_folder(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    a = make_mp3(tmp_path, "a.mp3")
    b = make_mp3(sub, "b.mp3")
    M.embed(a, dict(META, id="aaaaaaaaaaa"))
    entries = {e["name"]: e for e in M.scan_folder(str(tmp_path))}
    assert set(entries) == {"a.mp3", "b.mp3"}
    assert entries["a.mp3"]["has_id"] is True
    assert entries["b.mp3"]["has_id"] is False


@case("metadata.scan-folder.missing",
      "scan_folder on a missing dir returns an empty list",
      "metadata", "negative")
def test_scan_folder_missing(tmp_path):
    assert M.scan_folder(str(tmp_path / "gone")) == []
