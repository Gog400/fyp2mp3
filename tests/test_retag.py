"""Tests for the `retag` command (fyp2mp3.cli, retag_paths / retag_file).

These test files declare only their scenario-specific logic, importing the
shared steps, fixtures and assertions from ``tests/steps.py``:

* steps / helpers : run_retag(_json), seed_mixed_folder, strip_frames, ...
* fixtures        : prepared_data, to_test, mock_search, mock_artwork
* assertions      : assert_fyp2mp3_frame, assert_standard_tags, assert_artwork_* ...

Every test runs the real CLI `retag` logic against a fresh copy of the
pristine `init` folder -> `to_test`, so the original is never mutated. The
YouTube lookup is mocked to keep runs deterministic and offline.

Each test is tagged with the ``case(case_id, description, *tags)`` decorator so
the run report (``tests/test_report.md``) can identify it by name.
"""
from pathlib import Path

import pytest

from fyp2mp3 import metadata

import fyp2mp3.retagger as R
from steps import (
    INIT,
    INIT_EXPECTED,
    MOCK_ARTIST,
    MOCK_ID,
    MOCK_TITLE,
    assert_artwork_missing,
    assert_artwork_present,
    assert_bytes_equal,
    assert_file_changed,
    assert_file_unchanged,
    assert_no_fyp2mp3_frame,
    assert_rc_ok,
    assert_single_report,
    assert_standard_tags,
    assert_standard_tags_match,
    assert_fyp2mp3_frame,
    case,
    first_mp3,
    folders_identical,
    mock_artwork_fail,
    mock_embed_fail,
    mock_search_empty,
    mock_search_raise,
    mp3s,
    run_retag,
    run_retag_json,
    seed_mixed_folder,
    sha,
    standard_dict,
    strip_artwork,
    strip_frames,
    # fixtures (imported so pytest discovers them in this module)
    to_test,
    mock_search,
    mock_artwork,
    prepared_data,
)


@case("retag.dry-run.json",
      "--dry-run --json reports a would-be match without writing anything",
      "retag", "positive", "dry-run")
def test_retag_dry_run_json_changes_nothing(to_test, mock_search, capsys):
    data = run_retag_json(to_test, "--dry-run", capsys=capsys)

    # init and to_test must be byte-identical - nothing was written.
    assert folders_identical(INIT, to_test)
    for f in mp3s(to_test):
        assert_no_fyp2mp3_frame(f)

    # --json emits a machine-readable report describing the would-be match.
    item = assert_single_report(data, status="best_guess")
    assert item["match"]["id"] == MOCK_ID
    assert item["match"]["title"] == MOCK_TITLE


@case("retag.default.tags+frame",
      "default retag rewrites standard tags and embeds the fyp2mp3 frame",
      "retag", "positive")
def test_retag_updates_tags_and_embeds_frame(to_test, mock_search):
    assert_rc_ok(run_retag(to_test))
    f = first_mp3(to_test)

    assert_standard_tags(f, title=MOCK_TITLE, artist=MOCK_ARTIST)
    assert_fyp2mp3_frame(f, title=MOCK_TITLE)
    assert_artwork_present(f)


@case("retag.preserve.tags",
      "--preserve-tags keeps standard tags but still adds the fyp2mp3 frame",
      "retag", "positive", "preserve-tags")
def test_retag_preserve_tags_keeps_standard_tags(to_test, mock_search):
    assert_rc_ok(run_retag(to_test, "--preserve-tags"))
    f = first_mp3(to_test)

    # Standard, player-facing tags must be identical to the original.
    assert_standard_tags_match(f, INIT / INIT_EXPECTED)
    # But the machine-readable fyp2mp3 frame IS written with the matched id.
    assert_fyp2mp3_frame(f)
    # Artwork still intact.
    assert_artwork_present(f)


@case("retag.idempotent.embedded",
      "an already-tagged file is reported 'embedded' and left untouched",
      "retag", "positive", "idempotent")
def test_retag_is_idempotent_on_already_tagged(to_test, mock_search, capsys):
    # First pass tags the file.
    assert_rc_ok(run_retag(to_test))
    capsys.readouterr()  # drain the human-readable summary from pass #1
    before = sha(first_mp3(to_test))

    # Second pass: nothing to do -> reported as "embedded", file unchanged.
    data = run_retag_json(to_test, capsys=capsys)
    assert_file_unchanged(first_mp3(to_test), before)
    assert_single_report(data, status="embedded")


@case("retag.exact.video-id",
      "a [VIDEO_ID] filename resolves exactly without any search",
      "retag", "positive", "exact-id")
def test_retag_exact_via_video_id_filename(to_test, capsys, monkeypatch):
    # Prove the exact-id path does not call search at all.
    called = {"search": False}
    real_search = R.search

    def spy(*a, **k):
        called["search"] = True
        return real_search(*a, **k)

    monkeypatch.setattr(R, "search", spy)

    # Rename the copy so its filename ends in [VIDEO_ID].
    f = first_mp3(to_test)
    renamed = f.with_name(f"{f.stem} [{MOCK_ID}].mp3")
    f.rename(renamed)

    data = run_retag_json(to_test, capsys=capsys)

    # Exact match from the filename -> no YouTube search was required.
    assert called["search"] is False
    item = assert_single_report(data, status="matched")
    assert item["match"]["id"] == MOCK_ID


@case("retag.force-art",
      "--force-art re-attaches the cover even though art already exists",
      "retag", "positive", "force-art")
def test_retag_force_art_refetches_cover(to_test, mock_search, mock_artwork, capsys):
    # Tag the file once so it is a "fully tagged" file on the second pass.
    assert_rc_ok(run_retag(to_test))
    capsys.readouterr()  # drain the summary from the first pass
    f = first_mp3(to_test)
    old_art = metadata.read_artwork(str(f))

    # --force-art must refetch + rewrite the cover even though art exists.
    data = run_retag_json(to_test, "--force-art", capsys=capsys)
    new_art = metadata.read_artwork(str(f))
    assert new_art is not None
    assert new_art != old_art  # re-attached with the freshly fetched bytes

    assert_single_report(data, status="art")


@case("retag.no-match",
      "no candidates -> 'no_match', file untouched, nothing embedded",
      "retag", "negative", "no-match")
def test_retag_no_match_reports_and_writes_nothing(to_test, capsys, monkeypatch):
    monkeypatch.setattr(R, "search", lambda *a, **k: [])
    f = first_mp3(to_test)
    before = sha(f)

    data = run_retag_json(to_test, capsys=capsys)

    # Byte-identical - nothing was written.
    assert_file_unchanged(f, before)
    assert_no_fyp2mp3_frame(f)
    assert_single_report(data, status="no_match")


@case("retag.embed-metadata-disabled",
      "embed_metadata=false writes no frame (art-only backfill mode)",
      "retag", "negative", "embed-toggle")
def test_retag_embed_metadata_disabled_writes_no_frame(to_test, mock_search, monkeypatch):
    monkeypatch.setenv("FYP2MP3_EMBED_METADATA", "false")
    f = first_mp3(to_test)
    before = sha(f)

    assert_rc_ok(run_retag(to_test))

    # Nothing was embedded: no fyp2mp3 frame, file byte-identical to init.
    assert_file_unchanged(f, before)
    assert_no_fyp2mp3_frame(f)


@case("retag.embed-artwork-disabled",
      "embed_artwork=false does not fetch/add a missing cover",
      "retag", "negative", "embed-toggle", "artwork")
def test_retag_embed_artwork_disabled_does_not_add_cover(
        to_test, mock_search, monkeypatch, capsys):
    strip_artwork(to_test)
    monkeypatch.setenv("FYP2MP3_EMBED_ARTWORK", "false")

    def spy(*a, **k):
        raise AssertionError("fetch_artwork must not run with embed_artwork off")

    import fyp2mp3.downloader as D

    monkeypatch.setattr(D, "fetch_artwork", spy)

    data = run_retag_json(to_test, capsys=capsys)

    f = first_mp3(to_test)
    # Tags + fyp2mp3 frame are still embedded...
    assert_fyp2mp3_frame(f)
    assert_standard_tags(f, title=MOCK_TITLE, artist=MOCK_ARTIST)
    # ...but the cover stays missing (fetch_artwork never ran).
    assert_artwork_missing(f)
    assert_single_report(data)


@case("retag.backfill.artwork",
      "embed_artwork=true (default) backfills a missing cover",
      "retag", "positive", "artwork")
def test_retag_backfills_missing_artwork(to_test, mock_search, mock_artwork, capsys):
    strip_artwork(to_test)
    f = first_mp3(to_test)
    before = sha(f)
    assert_artwork_missing(f)

    data = run_retag_json(to_test, capsys=capsys)

    assert_artwork_present(f)  # cover now attached
    assert_file_changed(f, before)  # file did change
    assert_fyp2mp3_frame(f)
    assert_single_report(data)


@case("retag.album.genre.defaults",
      "no album -> 'yt-dlp · retag'; genre left untagged; title/artist from match",
      "retag", "positive", "defaults")
def test_retag_album_default_and_genre_handling(to_test, mock_search, capsys):
    # Original has explicit album "Trap House" + genre "Rap"; remove both.
    strip_frames(to_test, ("TALB", "TCON"))

    data = run_retag_json(to_test, capsys=capsys)

    f = first_mp3(to_test)
    # Album fell back to the placeholder; genre left untagged; title/artist
    # came from the matched track.
    assert_standard_tags(f, title=MOCK_TITLE, artist=MOCK_ARTIST,
                         album="yt-dlp · retag", genre=None)
    assert_single_report(data, status="best_guess")


@case("retag.dry-run.force-art",
      "--dry-run --force-art reports without writing (force-art suppressed)",
      "retag", "negative", "dry-run", "force-art")
def test_retag_dry_run_force_art_writes_nothing(to_test, mock_search, mock_artwork, capsys):
    # Tag the file once so it is fully tagged (so --force-art would otherwise act).
    assert_rc_ok(run_retag(to_test))
    capsys.readouterr()  # drain
    f = first_mp3(to_test)
    tagged_sha = sha(f)
    tagged_art = metadata.read_artwork(str(f))

    # --dry-run --force-art: must report without writing anything.
    data = run_retag_json(to_test, "--dry-run", "--force-art", capsys=capsys)

    # Byte-identical to the tagged state, cover unchanged.
    assert_file_unchanged(f, tagged_sha)
    assert metadata.read_artwork(str(f)) == tagged_art
    # Fully-tagged file reported "embedded" (dry-run suppresses the force-art).
    assert_single_report(data, status="embedded")


@case("retag.mixed.folder",
      "one run reports embedded / matched / best_guess for distinct file states",
      "retag", "positive", "mixed-state")
def test_retag_mixed_folder_reports_distinct_states(to_test, mock_search, capsys):
    paths = seed_mixed_folder(to_test)

    data = run_retag_json(to_test, capsys=capsys)
    by_name = {Path(d["file"]).name: d for d in data}
    assert len(data) == 3

    # Already-tagged file: reported embedded, untouched.
    assert by_name[Path(paths["tagged"]).name]["status"] == "embedded"
    # [VIDEO_ID] filename: exact match, no search required.
    vid_item = by_name[Path(paths["vid_id"]).name]
    assert vid_item["status"] == "matched"
    assert vid_item["match"]["id"] == MOCK_ID
    # Plain untagged copy: goes through search (mocked) -> best_guess.
    assert by_name[Path(paths["plain"]).name]["status"] == "best_guess"

    # On-disk frames all landed where expected.
    assert metadata.read_embedded(str(paths["tagged"]))["id"] == "TAGGED000001"
    assert metadata.read_embedded(str(paths["vid_id"]))["id"] == MOCK_ID
    assert metadata.read_embedded(str(paths["plain"])) is not None


@case("retag.scope.parameterized",
      "update scope: one tag / multiple tags / tag+artwork map to the right flags",
      "retag", "positive", "scope")
@pytest.mark.parametrize(
    "scenario, flags, exp_frame, exp_std_same_as_init, exp_art_changed",
    [
        # softly updates -> ONLY the machine-readable fyp2mp3 frame is added;
        # every standard tag keeps its original value (== "one tag updated").
        ("soft_one_tag_preserve", ["--preserve-tags"], True, True, False),
        # explicitly updates -> standard tags rewritten to match the lookup
        # (title/artist change) AND the fyp2mp3 frame is added (== multiple tags).
        ("explicit_multiple_tags", [], True, False, False),
        # explicitly updates tags AND re-attaches the cover artwork.
        ("explicit_tag_and_artwork", ["--force-art"], True, False, True),
        # does not update the tags at all (report-only).
        ("no_update_dry_run", ["--dry-run"], False, True, False),
    ],
)
def test_retag_scope_parameterized(
        scenario, flags, exp_frame, exp_std_same_as_init, exp_art_changed,
        to_test, mock_search, mock_artwork, capsys):
    f = first_mp3(to_test)
    before_std = standard_dict(f)
    init_art = metadata.read_artwork(str(f))

    data = run_retag_json(to_test, *flags, capsys=capsys)
    assert_single_report(data)

    after_std = standard_dict(f)
    frame = metadata.read_embedded(str(f))
    now_art = metadata.read_artwork(str(f))

    # fyp2mp3 frame: added or not.
    assert (frame is not None) is exp_frame

    # Standard tags: preserved (== before) or re-written.
    assert (after_std == before_std) is exp_std_same_as_init
    if exp_std_same_as_init:
        assert_standard_tags(f, title="Trap House", artist="Gucci Mane",
                             album="Trap House", genre="Rap")
    else:
        # Explicit update pulled in the matched title/artist.
        assert_standard_tags(f, title=MOCK_TITLE, artist=MOCK_ARTIST,
                             album="Trap House", genre="Rap")

    # Artwork: kept as the original bytes, or refreshed.
    if exp_art_changed:
        assert now_art is not None
        assert now_art != init_art  # re-attached with the freshly fetched cover
    else:
        assert now_art == init_art

    # The dry-run truly wrote nothing: byte-identical to the pristine copy.
    if scenario == "no_update_dry_run":
        assert_bytes_equal(f, INIT / INIT_EXPECTED)


# --------------------------------------------------------------------------- #
# negative tests: failure paths must FAIL, not silently produce a positive
# result or a modified file.
# --------------------------------------------------------------------------- #
@case("retag.search.error",
      "a YouTube lookup exception reports 'failed' and writes nothing",
      "retag", "negative", "failed")
def test_retag_search_error_reports_failed_and_writes_nothing(to_test, capsys, monkeypatch):
    mock_search_raise(monkeypatch)
    f = first_mp3(to_test)
    before = sha(f)

    data = run_retag_json(to_test, capsys=capsys)

    # It must not pretend to have matched anything.
    item = assert_single_report(data, status="failed")
    assert item["match"] is None
    assert_file_unchanged(f, before)
    assert_no_fyp2mp3_frame(f)


@case("retag.search.no-match",
      "no candidates -> 'no_match', never a positive result, file untouched",
      "retag", "negative", "no-match")
def test_retag_search_no_match_reports_no_match(to_test, capsys, monkeypatch):
    mock_search_empty(monkeypatch)
    f = first_mp3(to_test)
    before = sha(f)

    data = run_retag_json(to_test, capsys=capsys)

    item = assert_single_report(data, status="no_match")
    assert item["match"] is None
    assert_file_unchanged(f, before)
    assert_no_fyp2mp3_frame(f)


@case("retag.embed.failure",
      "a failed tag write reports 'failed' (not a false 'matched')",
      "retag", "negative", "failed")
def test_retag_embed_failure_reports_failed_and_writes_nothing(
        to_test, mock_search, capsys, monkeypatch):
    mock_embed_fail(monkeypatch)
    f = first_mp3(to_test)
    before = sha(f)

    data = run_retag_json(to_test, capsys=capsys)

    item = assert_single_report(data, status="failed")
    # A failed write must never be reported as a success, and must not be
    # reflected as a modified file even though a match was found.
    assert_file_unchanged(f, before)
    assert_no_fyp2mp3_frame(f)
    assert item["status"] == "failed"


@case("retag.artwork.failure",
      "artwork fetch failure reports art='failed', never a false 'ok'",
      "retag", "negative", "failed", "artwork")
def test_retag_artwork_failure_reports_art_failed_not_false_ok(
        to_test, mock_search, capsys, monkeypatch):
    mock_artwork_fail(monkeypatch)
    # Remove the cover so retag actually attempts to backfill it.
    strip_artwork(to_test)
    f = first_mp3(to_test)

    data = run_retag_json(to_test, capsys=capsys)

    # Tags + frame are legitimately written...
    item = assert_single_report(data, status="best_guess")
    assert_fyp2mp3_frame(f)
    assert_standard_tags(f, title=MOCK_TITLE, artist=MOCK_ARTIST)
    # ...but the cover fetch failed, so it must be reported as failed, and the
    # artwork must actually be absent (not a fake 'ok' with no bytes).
    assert item["art"] == "failed"
    assert_artwork_missing(f)