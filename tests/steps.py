"""Shared steps, fixtures and assertions for the whole fyp2mp3 test suite.

Centralizes the logic every test module needs so individual test files only
declare their scenario-specific behaviour. Each area is a self-contained
section (config / downloader / retag) following the same strategy:

* atomic *steps*  - run the CLI / seed a folder / strip tags (one action each)
* *helpers*       - cheap read-only queries over folders / files / cfg
* *fixtures*      - clean data prep, deterministic mocks
* *assertions*    - reusable checks that were duplicated across tests

A *step* performs one action and returns what a test needs to keep going; it
does not assert. Assertions live in separate ``assert_*`` helpers so they can
be reused and composed. Tests combine steps + assertions to express a scenario.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from fyp2mp3 import cli, metadata
from fyp2mp3.finder import Track
from fyp2mp3.downloader import DownloadResult

from mutagen.id3 import ID3

TEST_DATA = Path(__file__).parent / "test_data"
INIT = TEST_DATA / "init"
TO_TEST = TEST_DATA / "to_test"

# Canonical, post-retag metadata to assert against. It intentionally differs
# from the on-disk title so the *default* retag proves it rewrites the standard
# tags, while --preserve-tags proves it leaves them alone.
MOCK_ID = "dQw4w9WgXcQ"
MOCK_URL = f"https://www.youtube.com/watch?v={MOCK_ID}"
MOCK_TITLE = "Trap House (feat. Jeezy)"
MOCK_ARTIST = "Gucci Mane"
MOCK_TRACK = Track(id=MOCK_ID, url=MOCK_URL, title=MOCK_TITLE, artist=MOCK_ARTIST)

# The single source fixture: original MP3 with correct tags + art, NO fyp2mp3 frame.
INIT_EXPECTED = "Gucci Mane - Trap House.mp3"

# Standard, player-facing tag keys we care about.
STD_KEYS = ("title", "artist", "album", "genre")

# The reliability-oriented config knobs that must keep their pinned defaults.
RELIABILITY_DEFAULTS = {
    "player_clients": ["web_embedded"],
    "limit_rate": "1M",
    "restrict_filenames": False,
    "delay_between_requests": 2.0,
    "retry_backoff_base": 3.0,
    "retry_backoff_max": 30.0,
}


# --------------------------------------------------------------------------- #
# config helpers + assertions
# --------------------------------------------------------------------------- #
def env_override_cfg(monkeypatch, **values) -> None:
    """Set FYP2MP3_* env overrides (and clear any config file) before load."""
    monkeypatch.delenv("FYP2MP3_CONFIG", raising=False)
    for key, val in values.items():
        monkeypatch.setenv(f"FYP2MP3_{key.upper()}", val)


def assert_reliability_defaults(cfg) -> None:
    """Assert every reliability knob keeps its pinned default."""
    for key, val in RELIABILITY_DEFAULTS.items():
        assert cfg.get(key) == val, f"config[{key!r}] = {cfg.get(key)!r}, want {val!r}"


def invalid_cfg_env(monkeypatch, key: str, bad: str) -> None:
    """Inject an unparseable FYP2MP3_<key> env value (should be tolerated)."""
    monkeypatch.delenv("FYP2MP3_CONFIG", raising=False)
    monkeypatch.setenv(f"FYP2MP3_{key.upper()}", bad)


def assert_cfg_no_fake_default(cfg, key: str) -> None:
    """After a bad env override, the key must NOT silently become a sane value."""
    assert key in cfg, f"config lost key {key!r} after failed coercion"
    assert cfg[key] is not None, f"config[{key!r}] silently fell back to None"


def example_config_path() -> Path:
    """Path to config.example.yaml (repo root), or None if absent."""
    return Path(__file__).parent.parent / "config.example.yaml"


def assert_example_yaml_has(keys) -> None:
    """Assert config.example.yaml mentions every given key (spot check)."""
    path = example_config_path()
    if not path.exists():
        pytest.skip("config.example.yaml not present")
    text = path.read_text(encoding="utf-8")
    for key in keys:
        assert key in text, f"{key} missing from config.example.yaml"


# --------------------------------------------------------------------------- #
# downloader steps + assertions
# --------------------------------------------------------------------------- #
def download_result(url, *, okay=False, error=None, skipped=False, files=None) -> DownloadResult:
    """Build a DownloadResult with explicit defaults (mirrors test `_mk`)."""
    return DownloadResult(url=url, okay=okay, error=error,
                          skipped=skipped, files=files or [])


def player_clients_cfg(*clients, **overrides) -> dict:
    """Config dict for downloader tests: pin player_clients + any overrides."""
    cfg = {"player_clients": list(clients)}
    cfg.update(overrides)
    return cfg


def sample_formats() -> list[dict]:
    """Two formats exercising the mixed float/str key the sort can crash on."""
    return [
        {"format_id": "a", "ext": "m4a", "acodec": "mp4a", "vcodec": "none",
         "tbr": 192.0, "customfield": 192.0, "url": "http://a"},
        {"format_id": "b", "ext": "mp3", "acodec": "mp3", "vcodec": "none",
         "tbr": "128", "customfield": "192k", "url": "http://b"},
    ]


def format_ids(formats) -> set[str]:
    """The set of format_id values across a formats list."""
    return {f["format_id"] for f in formats}


def assert_format_ids(formats, expected) -> None:
    """Assert the format_id set of ``formats`` equals ``expected``."""
    assert format_ids(formats) == expected, f"{format_ids(formats)!r} != {expected!r}"


def assert_ok(res: DownloadResult) -> None:
    assert res.okay is True, f"expected success, got {res!r}"


def assert_failed(res: DownloadResult, error_contains: str | None = None) -> None:
    assert res.okay is False and res.skipped is False, f"expected failure, got {res!r}"
    if error_contains is not None:
        assert error_contains in (res.error or ""), \
            f"error {res.error!r} does not contain {error_contains!r}"


def assert_skipped(res: DownloadResult) -> None:
    assert res.skipped is True and res.okay is False, f"expected skip, got {res!r}"


def assert_call_sequence(calls: list, expected: list) -> None:
    """Assert a mocked call-sequence equals ``expected`` exactly."""
    assert calls == expected, f"call sequence {calls!r} != expected {expected!r}"


# --------------------------------------------------------------------------- #
# generic helpers (files / folders / stdout JSON)
# --------------------------------------------------------------------------- #
def mp3s(folder) -> list[Path]:
    """Every mp3 under ``folder``, deterministically sorted."""
    return sorted(Path(folder).rglob("*.mp3"))


def first_mp3(folder) -> Path:
    """The single expected mp3 in a folder (fails loudly if not exactly one)."""
    files = mp3s(folder)
    assert len(files) == 1, f"expected exactly one mp3 in {folder}, got {files}"
    return files[0]


def sha(path) -> str:
    """SHA-256 hex digest of a file's bytes (byte-level identity)."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def folders_identical(a, b) -> bool:
    """True if every mp3 under two folders is byte-for-byte identical."""
    fa, fb = mp3s(a), mp3s(b)
    if len(fa) != len(fb):
        return False
    return all(sha(x) == sha(y) for x, y in zip(fa, fb))


def standard_dict(path) -> dict:
    """Standard tags as {key: value-or-None} for the keys in STD_KEYS."""
    d = metadata.read_standard(str(path))
    return {k: d.get(k) for k in STD_KEYS}


def read_json_out(capsys) -> list:
    """Read + parse the JSON that a --json CLI call wrote to stdout."""
    out = capsys.readouterr().out
    return json.loads(out)


# --------------------------------------------------------------------------- #
# retag steps (one action each; no assertions)
# --------------------------------------------------------------------------- #
def run_retag(folder, *flags) -> int:
    """Run the real retag CLI against ``folder`` and return its exit code."""
    return cli.main(["retag", str(folder), *flags])


def mock_search_raise(monkeypatch, exc=RuntimeError("boom")):
    """Make the YouTube lookup raise, exercising the 'failed' path."""
    import fyp2mp3.retagger as R

    def _raise(*a, **k):
        raise exc

    monkeypatch.setattr(R, "search", _raise)


def mock_search_empty(monkeypatch):
    """Make the YouTube lookup return no candidates (the 'no_match' path)."""
    import fyp2mp3.retagger as R

    monkeypatch.setattr(R, "search", lambda *a, **k: [])


def mock_embed_fail(monkeypatch):
    """Force metadata.embed to report failure, exercising status='failed'."""
    import fyp2mp3.retagger as R

    monkeypatch.setattr(R.metadata, "embed", lambda *a, **k: False)


def mock_artwork_fail(monkeypatch):
    """Force artwork fetch to return nothing, exercising art='failed'."""
    import fyp2mp3.downloader as D

    monkeypatch.setattr(D, "fetch_artwork", lambda *a, **k: None)


def run_retag_json(folder, *flags, capsys=None) -> list:
    """Run retag --json and return the parsed JSON report.

    The JSON is written to stdout, so callers must pass the capsys capture
    fixture (already drained of any earlier output) to read it back.
    """
    assert capsys is not None, "run_retag_json requires the capsys fixture"
    capsys.readouterr()  # discard any prior output (e.g. a summary from pass #1)
    rc = run_retag(folder, "--json", *flags)
    assert rc == 0, f"retag --json exited {rc}"
    return read_json_out(capsys)


# --------------------------------------------------------------------------- #
# inspect steps (one action each; no assertions)
# --------------------------------------------------------------------------- #
def run_inspect(path, *flags) -> int:
    """Run the real inspect CLI against ``path`` and return its exit code."""
    return cli.main(["inspect", path, *flags])


def run_inspect_json(path, *flags, capsys=None):
    """Run ``inspect --json`` and return the parsed JSON report.

    JSON is written to stdout, so callers must pass the ``capsys`` capture
    fixture (already drained of any earlier output) to read it back.
    """
    assert capsys is not None, "run_inspect_json requires the capsys fixture"
    capsys.readouterr()  # discard any prior output
    rc = run_inspect(path, "--json", *flags)
    assert rc == 0, f"inspect --json exited {rc}"
    return read_json_out(capsys)


def assert_inspect_single(data, path: str) -> dict:
    """A single-file inspect JSON record: identity + no fabricated tags."""
    assert isinstance(data, dict), f"expected a dict record, got {type(data)}"
    assert data.get("file") == path, f"record file {data.get('file')!r} != {path!r}"
    assert data.get("title") and data.get("artist"), \
        "inspect failed to surface the standard title/artist tags"
    return data


def assert_inspect_dir(data, count: int | None = None) -> list:
    """A folder inspect JSON report: a list of per-file records."""
    assert isinstance(data, list), f"expected a list, got {type(data)}"
    if count is not None:
        assert len(data) == count, f"expected {count} record(s), got {len(data)}"
    for rec in data:
        assert rec.get("file") and rec.get("path"), \
            "every folder record must carry its file name and path"
    return data


def reset_scratch(folder: Path) -> None:
    """Ensure ``folder`` exists and is empty (used to prepare/clean to_test)."""
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True, exist_ok=True)


def strip_frames(folder, frames: tuple) -> None:
    """Remove the named ID3 frames (e.g. TALB, TCON) from every mp3 copy."""
    for f in mp3s(folder):
        audio = ID3(str(f))
        for frame in frames:
            audio.delall(frame)
        audio.save(str(f), v2_version=3)


def strip_artwork(folder) -> None:
    """Remove the embedded front-cover APIC frame from every mp3 copy."""
    for f in mp3s(folder):
        audio = ID3(str(f))
        audio.delall("APIC")
        audio.save(str(f), v2_version=3)


def embed_frame(path, *, vid: str = "TAGGED000001") -> None:
    """Embed a fyp2mp3 frame into ``path`` (preserving existing standard tags)."""
    metadata.embed(
        str(path),
        {"id": vid, "url": f"https://www.youtube.com/watch?v={vid}",
         "title": "Trap House", "artist": "Gucci Mane", "source": "retag",
         "album": "Trap House"},
        preserve_standard=True,
    )


def seed_mixed_folder(folder: Path) -> dict:
    """Build a folder with three distinct states from the pristine init copy.

    The `to_test` fixture already copied init in as a plain, untagged file; we
    reuse that as the "plain" state and add the other two.
    """
    src = INIT / INIT_EXPECTED
    base = src.stem

    # a) already-tagged copy: embed a fyp2mp3 frame (keeps its standard tags/art).
    tagged = folder / f"{base} (tagged).mp3"
    shutil.copy2(src, tagged)
    embed_frame(tagged, vid="TAGGED000001")

    # b) [VIDEO_ID] copy: filename carries the id -> exact match, no search.
    vid_path = folder / f"{base} [{MOCK_ID}].mp3"
    shutil.copy2(src, vid_path)

    # c) plain untagged state = the init copy already present in `folder`.
    plain = folder / INIT_EXPECTED

    return {"tagged": tagged, "vid_id": vid_path, "plain": plain}


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def prepared_data():
    """Guarantee a clean, valid run before *every* test.

    Validates that the pristine `init` fixture is present and is exactly the
    kind of file retag targets (has standard tags + artwork, but no `fyp2mp3`
    frame), and clears `to_test` so no scratch state leaks between tests. This
    runs before the `to_test` fixture copies init in.
    """
    # 1) Source data must exist; otherwise skip rather than fail confusingly.
    if not INIT.is_dir() or not (INIT / INIT_EXPECTED).exists():
        pytest.skip(f"missing retag fixture data: {INIT / INIT_EXPECTED}")

    # 2) Source must be a valid, pristine retag target.
    rec = metadata.read_all(str(INIT / INIT_EXPECTED))
    assert rec.get("title") and rec.get("artist"), "init mp3 missing standard tags"
    assert rec.get("artwork"), "init mp3 missing artwork"
    assert "fyp2mp3" not in rec, "init mp3 must not already carry a fyp2mp3 frame"

    # 3) Ensure a clean scratch folder for this run.
    reset_scratch(TO_TEST)
    yield
    # 4) And leave no copies behind afterwards.
    reset_scratch(TO_TEST)


@pytest.fixture()
def to_test():
    """Fresh copy of init -> to_test for each test."""
    if TO_TEST.exists():
        shutil.rmtree(TO_TEST)
    shutil.copytree(INIT, TO_TEST)
    return TO_TEST


@pytest.fixture()
def mock_search(monkeypatch):
    """Stub the YouTube lookup so retag is deterministic and offline."""
    import fyp2mp3.retagger as R

    monkeypatch.setattr(R, "search", lambda *a, **k: [MOCK_TRACK])


@pytest.fixture()
def mock_artwork(monkeypatch):
    """Hermetic cover-art source: deterministic JPEG bytes, no ffmpeg."""
    import fyp2mp3.downloader as D

    FAKE_JPEG = b"\xff\xd8\xff\xe0" + b"FAKE-ARTWORK-BYTES" * 20
    monkeypatch.setattr(D, "fetch_artwork", lambda *a, **k: FAKE_JPEG)
    monkeypatch.setattr(D, "_normalize_artwork", lambda data, **k: data)
    monkeypatch.setattr(D, "_guess_image_mime", lambda data: "image/jpeg")
    return FAKE_JPEG


# --------------------------------------------------------------------------- #
# retag assertions
# --------------------------------------------------------------------------- #
_UNSET = object()


def case(case_id: str, description: str, *tags: str):
    """Decorate a test with a stable id, description and tags.

    Replaces route comments about the tests with machine- and human-readable
    metadata that the report plugin (``conftest.py``) reads back to say which
    test failed and why. Example::

        @case("retag.preserve.tags", "tags preserved while fyp2mp3 frame added",
              "retag", "positive", "preserve-tags")
        def test_...(): ...
    """
    tags = tuple(tags)

    def deco(func):
        func.__case_id__ = case_id
        func.__case_desc__ = description
        func.__case_tags__ = tags
        # Expose as pytest markers too so `-m` selection / listing works.
        func.pytestmark = getattr(func, "pytestmark", []) + [
            pytest.mark.case_id(case_id),
            pytest.mark.case_desc(description),
        ]
        return func

    return deco


def assert_rc_ok(rc: int) -> None:
    assert rc == 0, f"retag exited with code {rc}"


def assert_single_report(data: list, status: str | None = None) -> dict:
    """Assert ``data`` holds exactly one report item; optionally check status."""
    assert len(data) == 1, f"expected a single retag report, got {len(data)}"
    item = data[0]
    if status is not None:
        assert item["status"] == status, f"expected status {status!r}, got {item['status']!r}"
    return item


def assert_fyp2mp3_frame(path, *, vid: str = MOCK_ID, title: str | None = None,
                       source: str = "retag") -> dict:
    """Assert the file carries a fyp2mp3 frame with the expected identity."""
    emb = metadata.read_embedded(str(path))
    assert emb is not None, f"{path} has no fyp2mp3 frame"
    assert emb["id"] == vid
    assert emb["source"] == source
    if title is not None:
        assert emb["title"] == title
    return emb


def assert_no_fyp2mp3_frame(path) -> None:
    assert metadata.read_embedded(str(path)) is None, f"{path} unexpectedly has a fyp2mp3 frame"


def assert_standard_tags(path, *, title=_UNSET, artist=_UNSET,
                         album=_UNSET, genre=_UNSET) -> dict:
    """Assert specific standard tags equal expected values.

    Only the keys passed are checked. ``None`` is a valid expected value and
    means the tag must be absent; pass ``_UNSET`` (the default, or omit the
    kwarg) to skip checking a key.
    """
    std = metadata.read_standard(str(path))
    expected = {"title": title, "artist": artist, "album": album, "genre": genre}
    for key, val in expected.items():
        if val is _UNSET:
            continue
        if val is None:
            assert key not in std, f"{path} unexpectedly has tag {key!r}={std[key]!r}"
        else:
            assert std.get(key) == val, f"{path} tag {key!r}: {std.get(key)!r} != {val!r}"
    return std


def assert_standard_tags_match(path, other) -> dict:
    """Assert two files have identical standard tags (both files real)."""
    ours = standard_dict(path)
    theirs = standard_dict(other)
    assert ours == theirs, f"standard tags differ: {ours} != {theirs}"
    return ours


def assert_artwork_present(path) -> bytes:
    art = metadata.read_artwork(str(path))
    assert art is not None, f"{path} has no artwork"
    return art


def assert_artwork_missing(path) -> None:
    assert metadata.read_artwork(str(path)) is None, f"{path} unexpectedly has artwork"


def assert_file_unchanged(path, before: str) -> None:
    assert sha(path) == before, f"{path} was modified (sha changed)"


def assert_file_changed(path, before: str) -> None:
    assert sha(path) != before, f"{path} was NOT modified (sha unchanged)"


def assert_bytes_equal(path, other) -> None:
    """Assert two files are byte-for-byte identical."""
    assert sha(path) == sha(other), f"{path} != {other} (sha mismatch)"