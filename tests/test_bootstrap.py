"""Tests for the local-library bootstrapper + registry download dedupe wiring."""
import pytest

from fyp2mp3 import db as DB
from fyp2mp3 import bootstrap
from fyp2mp3 import registry as R
from fyp2mp3 import metadata
from fyp2mp3.downloader import DownloadResult

from steps import case


@pytest.fixture()
def conn():
    c = DB.connect(":memory:")
    DB.initialize(c)
    c.commit()
    yield c
    c.close()


def _make_media(folder, name: str, *, embedded_id=None) -> object:
    """Create a file (optionally with an embedded fyp2mp3 id) and return it."""
    p = folder / name
    p.write_bytes(b"\x00" * 16)
    if embedded_id:
        metadata.embed(
            str(p),
            {"id": embedded_id, "url": f"https://www.youtube.com/watch?v={embedded_id}",
             "title": "A Title", "artist": "An Artist", "source": "direct"},
            preserve_standard=True,
        )
    return p


@case("bootstrap.scan.sources",
      "embedded id is preferred, then filename, then none",
      "bootstrap", "positive")
def test_scan_id_sources(tmp_path):
    _make_media(tmp_path, "Song One.mp3", embedded_id="EMBEDDED0001")
    _make_media(tmp_path, "Track [FILENAME001].mp3")
    _make_media(tmp_path, "NoIdHere.mp3")
    recs = bootstrap.scan_local_library(tmp_path)
    by_source = {r["id_source"]: r["video_id"] for r in recs}
    assert by_source["embedded"] == "EMBEDDED0001"
    assert by_source["filename"] == "FILENAME001"
    assert by_source[None] is None
    assert len(recs) == 3


@case("bootstrap.scan.extensions",
      "only the configured media extensions are scanned",
      "bootstrap", "positive")
def test_scan_extensions(tmp_path):
    _make_media(tmp_path, "a.mp3", embedded_id="IDMP30000001")
    _make_media(tmp_path, "b.m4a", embedded_id="IDM4A0000001")
    _make_media(tmp_path, "c.webm", embedded_id="IDWEBM000001")
    _make_media(tmp_path, "d.opus", embedded_id="IDOPUS000001")
    _make_media(tmp_path, "e.flac", embedded_id="IDFLAC000001")  # not scanned
    _make_media(tmp_path, "f.txt")  # not scanned
    recs = bootstrap.scan_local_library(tmp_path)
    assert {r["video_id"] for r in recs} == {
        "IDMP30000001", "IDM4A0000001", "IDWEBM000001", "IDOPUS000001"
    }


@case("bootstrap.folder.upsert",
      "discoverable tracks are registered as downloaded; skips reported",
      "bootstrap", "positive")
def test_bootstrap_folder_upsert(conn, tmp_path):
    _make_media(tmp_path, "Song One.mp3", embedded_id="EMBEDDED0001")
    _make_media(tmp_path, "Track [FILENAME001].mp3")
    _make_media(tmp_path, "NoIdHere.mp3")
    res = bootstrap.bootstrap_folder(conn, tmp_path)
    assert res["scanned"] == 3
    assert res["inserted"] == 2
    assert res["skipped_no_id"] == 1
    assert R.get_track(conn, "EMBEDDED0001")["state"] == "downloaded"
    assert R.get_track(conn, "EMBEDDED0001")["source"] == "bootstrapped"
    assert R.get_track(conn, "FILENAME001")["state"] == "downloaded"
    assert R.track_exists(conn, "NoIdHere") is False


@case("bootstrap.folder.idempotent",
      "re-scanning is idempotent (second pass updates, not duplicates)",
      "bootstrap", "positive")
def test_bootstrap_idempotent(conn, tmp_path):
    _make_media(tmp_path, "Song One.mp3", embedded_id="EMBEDDED0001")
    first = bootstrap.bootstrap_folder(conn, tmp_path)
    second = bootstrap.bootstrap_folder(conn, tmp_path)
    assert first["inserted"] == 1
    assert second["inserted"] == 0
    assert second["updated"] == 1
    assert R.count_by_state(conn) == {"downloaded": 1, "blacklisted": 0,
                                      "previously_seen": 0}


# --------------------------------------------------------------------------- #
# CLI wiring: registry blocks downloads
# --------------------------------------------------------------------------- #
@case("download.registry.blocks",
      "downloaded/blacklisted are skipped; previously_seen stays downloadable",
      "download", "positive")
def test_registry_blocks_download(tmp_path):
    import fyp2mp3.cli as C

    cfg = {"db_path": str(tmp_path / "t.db"), "embed_metadata": True}
    DB.ensure_db(cfg)
    with DB.open_db(cfg) as conn:
        R.upsert_track(conn, "known000001", state="downloaded")    # owned -> skip
        R.upsert_track(conn, "bad00000001", state="blacklisted")   # suppressed -> skip
        R.upsert_track(conn, "seen0000001")                        # seen -> download OK

    items = [
        ("https://www.youtube.com/watch?v=known000001", None),
        ("https://www.youtube.com/watch?v=bad00000001", None),
        ("https://www.youtube.com/watch?v=seen0000001", None),
        ("https://www.youtube.com/watch?v=fresh000001", None),
    ]
    blocked = set(C._existing_mp3_ids(None)) | C._registry_download_blocked(cfg, items)
    kept, already = C.partition_download_items(items, blocked)
    assert already == 2
    assert [u for u, _ in kept] == [
        "https://www.youtube.com/watch?v=seen0000001",
        "https://www.youtube.com/watch?v=fresh000001",
    ]


@case("download.records.history",
      "successful downloads are recorded as downloaded with a file path",
      "download", "positive")
def test_record_downloads(tmp_path):
    import fyp2mp3.cli as C

    cfg = {"db_path": str(tmp_path / "t.db"), "embed_metadata": True}
    DB.ensure_db(cfg)
    ok = DownloadResult(url="u", okay=True, files=["/m/mp3.mp3"], info={"id": "done0000001"})
    fail = DownloadResult(url="u", okay=False, error="boom")
    items = [
        ("https://www.youtube.com/watch?v=done0000001", None),
        ("https://www.youtube.com/watch?v=fail0000001", None),
    ]
    changed = C._record_downloads(cfg, items, [ok, fail])
    assert changed == 1
    with DB.open_db(cfg) as conn:
        row = R.get_track(conn, "done0000001")
        assert row["state"] == "downloaded"
        assert row["file_path"] == "/m/mp3.mp3"
        assert R.track_exists(conn, "fail0000001") is False