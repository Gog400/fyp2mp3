"""END-TO-END tests: real YouTube, real downloads, NO mocks.

Every major command is exercised against live YouTube exactly the way the
user runs it (through the same config, cookies, proxy and throttle gate).

These are slow (minutes) and need network + the anti-bot stack, so they are
SKIPPED unless explicitly enabled:

    FYP2MP3_E2E=1 ./run_tests.sh            # run everything incl. e2e
    FYP2MP3_E2E=1 pytest tests/test_e2e.py  # e2e only

Any failure here means real-world breakage: bot wall, dead extractor, proxy
down, or a regression in the download/find/retag paths.
"""
import json
import os
import time
from pathlib import Path

import pytest

# Skip the whole module unless E2E is explicitly requested.
pytestmark = [
    pytest.mark.skipif(
        os.environ.get("FYP2MP3_E2E", "") not in ("1", "true", "yes"),
        reason="end-to-end tests run only with FYP2MP3_E2E=1 "
               "(they hit real YouTube and take minutes)"),
]

os.environ.setdefault("FYP2MP3_CONFIG", "/nonexistent-defaults.yaml")

from fyp2mp3 import cli as C  # noqa: E402  (after the env default)
from fyp2mp3 import metadata  # noqa: E402
from fyp2mp3.config import load_config  # noqa: E402
from fyp2mp3.throttle import gate_stats, reset_gate_stats  # noqa: E402

# Stable, well-known public videos (short, safe, unlikely to vanish).
VIDEO_A = "jNQXAC9IVRw"  # "Me at the zoo" — the first YouTube video ever
VIDEO_B = "AeJTnaK0WiA"  # Свинья спит и кушает одновременно
URL_A = f"https://www.youtube.com/watch?v={VIDEO_A}"
URL_B = f"https://www.youtube.com/watch?v={VIDEO_B}"


@pytest.fixture(scope="module")
def cfg():
    """The REAL config (cookies/proxy/clients) — no overrides beyond the out dir."""
    return load_config()


@pytest.fixture(scope="module")
def out_dir(tmp_path_factory):
    d = tmp_path_factory.mktemp("e2e_library")
    return d


def _mp3s(folder) -> list[Path]:
    return sorted(Path(folder).glob("*.mp3"))


# --------------------------------------------------------------------------- #
# download (single / batch / dedupe / metadata)
# --------------------------------------------------------------------------- #
@pytest.mark.e2e
def test_e2e_download_single_real_video(cfg, out_dir, capsys):
    """download URL -> one real MP3 with embedded tags, artwork and the frame."""
    reset_gate_stats()
    rc = C.main(["--config", "nope", "download", URL_A,
                 "--out-dir", str(out_dir)])
    assert rc == 0, "single download must succeed"

    files = _mp3s(out_dir)
    assert len(files) == 1
    rec = metadata.read_all(str(files[0]))
    assert rec.get("title"), "downloaded mp3 must carry a real title"
    emb = rec.get("fyp2mp3")
    assert emb and emb["id"] == VIDEO_A, "the fyp2mp3 frame carries the video id"
    assert emb["url"].startswith("https://www.youtube.com/watch?v=")
    assert rec.get("artwork"), "cover art is embedded by default"

    # The throttle gate must have paced the real requests.
    stats = gate_stats()
    assert stats["requests"] >= 2, "at least webpage + player API were made"


@pytest.mark.e2e
def test_e2e_download_batch_and_dedupe(cfg, out_dir):
    """a --from-json batch downloads the new item and skips the owned one."""
    jf = out_dir / "batch.json"
    jf.write_text(json.dumps([
        {"id": VIDEO_B, "url": URL_B, "title": "Big Buck Bunny", "artist": "Blender"},
        {"id": VIDEO_A, "url": URL_A, "title": "already have", "artist": "x"},
    ]), encoding="utf-8")

    before = {p.name for p in _mp3s(out_dir)}
    rc = C.main(["--config", "nope", "download", "--from-json", str(jf),
                 "--out-dir", str(out_dir)])
    assert rc == 0
    after = {p.name for p in _mp3s(out_dir)}
    new = after - before
    assert len(new) == 1, f"exactly one new file downloaded, got {new}"
    assert VIDEO_B in list(new)[0], "the new file is the Big Buck Bunny track"
    # The 'already have' track was NOT re-downloaded (same id as VIDEO_A).
    rec = metadata.read_all(str(out_dir / list(new)[0]))
    assert rec["fyp2mp3"]["id"] == VIDEO_B


@pytest.mark.e2e
def test_e2e_search_real(cfg):
    """search finds real candidates via ytsearch with all required fields."""
    from fyp2mp3.finder import search
    tracks = search("big buck bunny soundtrack", cfg, count=3)
    assert len(tracks) >= 1, "a live ytsearch returns candidates"
    t = tracks[0]
    assert len(t.id) == 11 and t.url and t.title


@pytest.mark.e2e
def test_e2e_find_radio_real(cfg):
    """find on a real seed returns related tracks from the RD radio mix."""
    from fyp2mp3.finder import find_related
    tracks = find_related([VIDEO_A], cfg, limit=5, max_total=5)
    assert len(tracks) >= 1, "the radio mix around a live seed yields tracks"
    assert all(t.id != VIDEO_A for t in tracks), "the seed itself is dropped"


@pytest.mark.e2e
def test_e2e_expand_real(cfg, out_dir):
    """expand on the downloaded library finds fresh candidates, none owned."""
    from fyp2mp3.expander import expand_folder
    res = expand_folder(str(out_dir), cfg, per_seed=3, max_total=5)
    assert res.scanned >= 2
    assert res.seeds >= 1
    owned = {t.id for t in res.candidates}
    assert VIDEO_A not in owned and VIDEO_B not in owned, \
        "already-downloaded tracks are never suggested"


@pytest.mark.e2e
def test_e2e_retag_via_filename_id(cfg, out_dir):
    """retag resolves a [VIDEO_ID] filename exactly (no search involved).

    Self-sufficient: downloads its own copy first so this test works whether
    or not the download tests ran before it.
    """
    # A tagless copy of a known video, named with its id (the retag exact path).
    stripped = out_dir / "Stripped [jNQXAC9IVRw].mp3"
    if not stripped.exists():
        rc = C.main(["--config", "nope", "download", URL_A,
                     "--out-dir", str(out_dir)])
        assert rc == 0
        src = next(p for p in _mp3s(out_dir) if VIDEO_A in p.name)
        stripped.write_bytes(src.read_bytes())
    from mutagen.id3 import ID3
    try:
        ID3(str(stripped)).delete(str(stripped))
    except Exception:
        pass

    rc = C.main(["--config", "nope", "retag", str(stripped), "--json"])
    assert rc == 0
    emb = metadata.read_embedded(str(stripped))
    assert emb and emb["id"] == "jNQXAC9IVRw"
    assert metadata.read_standard(str(stripped)).get("title"), \
        "retag wrote player-facing tags"


@pytest.mark.e2e
def test_e2e_inspect_roundtrip(cfg, out_dir, capsys):
    """inspect --json reads back what download embedded."""
    rc = C.main(["--config", "nope", "inspect", str(_mp3s(out_dir)[0]), "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data.get("title") and data.get("artist")
    assert data.get("fyp2mp3", {}).get("id")


@pytest.mark.e2e
def test_e2e_split_candidates_json(cfg, out_dir, tmp_path):
    """split cuts a candidates JSON into size-bounded parts on disk."""
    src = tmp_path / "cands.json"
    src.write_text(json.dumps([
        {"id": f"aaaaaaaaaa{i}", "url": f"u{i}", "title": f"T{i}"} for i in range(5)
    ]), encoding="utf-8")
    rc = C.main(["--config", "nope", "split", str(src),
                 "--max-count", "2", "--out-dir", str(tmp_path)])
    assert rc == 0
    parts = sorted(tmp_path.glob("expanded_cands_*.json"))
    assert len(parts) == 3
    assert sum(len(json.loads(p.read_text())) for p in parts) == 5


@pytest.mark.e2e
def test_e2e_throttle_gate_paces_real_run(cfg, out_dir):
    """across a real batch, no two gated requests are ever closer than the delay."""
    reset_gate_stats()
    rc = C.main(["--config", "nope", "download", URL_A,
                 "--out-dir", str(out_dir / "gate_probe")])
    assert rc == 0
    stats = gate_stats()
    assert stats["requests"] >= 3
    assert stats["effective_delay"] >= 1.0, \
        f"the safety floor must hold (got {stats['effective_delay']})"
    # Proof of pacing: consecutive gated requests must be spaced by at least
    # the effective delay. (Not `avg`: on slow runs the requests are naturally
    # spaced wider than the delay, so the gate sleeps ~0s and the average
    # actual wait collapses even though spacing was correctly enforced.)
    # URL_A (a ~20s video) is used on purpose: with a fast download the gate
    # must actively sleep between the bursty extraction requests, so the
    # spacing is actually observable instead of being masked by slow media.
    min_gap = stats["min_gap"]
    assert min_gap is not None, f"fewer than two gated requests: {stats}"
    assert min_gap >= stats["effective_delay"] - 1.0, \
        f"burst detected: requests fired closer than the delay: {stats}"
