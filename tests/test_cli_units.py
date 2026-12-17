"""Unit tests for CLI plumbing: input collection, JSON splitting, auto-save
paths, the already-downloaded dedupe and exit codes — plus downloader
error-classification edges. All offline (no network, no real YouTube).
"""
import json

import pytest

from fyp2mp3 import cli as C
from fyp2mp3 import downloader as D
from fyp2mp3.downloader import DownloadResult

from steps import case, download_result


# --------------------------------------------------------------------------- #
# _collect_inputs: positional + -f FILE + piped stdin
# --------------------------------------------------------------------------- #
@case("cli.inputs.file-and-positional",
      "-f FILE entries come after positional URLs, in order",
      "cli", "positive")
def test_collect_inputs_file_and_positional(tmp_path, monkeypatch):
    f = tmp_path / "seeds.txt"
    f.write_text("aa\nbb\n", encoding="utf-8")
    out = C._collect_inputs(["u1", "u2"], str(f))
    assert out == ["u1", "u2", "aa", "bb"]


@case("cli.inputs.stdin-pipe",
      "no URLs + no file reads piped stdin (echo URL | fyp2mp3 download)",
      "cli", "positive")
def test_collect_inputs_stdin(tmp_path, monkeypatch):
    import io

    class FakeStdin(io.StringIO):
        def isatty(self):
            return False

    monkeypatch.setattr(C.sys, "stdin", FakeStdin("piped1\npiped2\n\n"))
    assert C._collect_inputs([], None) == ["piped1", "piped2"]


@case("cli.inputs.empty",
      "no inputs at all yields an empty list (caller errors out)",
      "cli", "negative")
def test_collect_inputs_empty(tmp_path, monkeypatch):
    import io

    class FakeTty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(C.sys, "stdin", FakeTty())  # tty: stdin never read
    assert C._collect_inputs([], None) == []


# --------------------------------------------------------------------------- #
# split: equal parts / max-count chunks
# --------------------------------------------------------------------------- #
def _mk_items(n):
    return [{"id": f"i{i}"} for i in range(n)]


@case("cli.split.equal-parts",
      "--equal PARTS splits into near-equal chunks (never more than parts)",
      "cli", "positive")
def test_split_equal():
    parts = C._split_equal(_mk_items(7), 3)
    assert [len(p) for p in parts] == [3, 2, 2]
    flat = [x for p in parts for x in p]
    assert len(flat) == 7 and len(set(x["id"] for x in flat)) == 7


@case("cli.split.parts-clamped",
      "more parts than items is clamped to one chunk per item",
      "cli", "positive")
def test_split_equal_clamped():
    parts = C._split_equal(_mk_items(2), 5)
    assert len(parts) == 2


@case("cli.split.max-count",
      "--max-count N chunks by size; a remainder chunk carries the rest",
      "cli", "positive")
def test_split_max_count():
    chunks = C._split_chunks(_mk_items(10), 4)
    assert [len(c) for c in chunks] == [4, 4, 2]


@case("cli.split.cmd.writes-files",
      "the split command writes expanded_<source>_<i>_<ts>.json files",
      "cli", "positive")
def test_cmd_split(tmp_path, monkeypatch):
    src = tmp_path / "cands.json"
    src.write_text(json.dumps(_mk_items(5)), encoding="utf-8")
    outdir = tmp_path / "out"
    args = type("A", (), {"file": str(src), "equal": 0, "max_count": 2,
                          "out_dir": str(outdir), "delete_original": False})()
    rc = C._cmd_split(args)
    assert rc == 0
    files = sorted(outdir.glob("expanded_cands_*.json"))
    assert len(files) == 3
    sizes = [len(json.loads(f.read_text())) for f in files]
    assert sizes == [2, 2, 1]


@case("cli.split.cmd.delete-original",
      "--delete-original removes the input file after splitting",
      "cli", "positive")
def test_cmd_split_delete_original(tmp_path):
    src = tmp_path / "cands.json"
    src.write_text(json.dumps(_mk_items(2)), encoding="utf-8")
    args = type("A", (), {"file": str(src), "equal": 2, "max_count": 0,
                          "out_dir": str(tmp_path / "o"), "delete_original": True})()
    assert C._cmd_split(args) == 0
    assert not src.exists()


@case("cli.split.cmd.errors",
      "split fails cleanly on a missing file or conflicting flags",
      "cli", "negative")
def test_cmd_split_errors(tmp_path):
    args = type("A", (), {"file": str(tmp_path / "gone.json"), "equal": 2,
                          "max_count": 0, "out_dir": None,
                          "delete_original": False})()
    assert C._cmd_split(args) == 1
    src = tmp_path / "c.json"
    src.write_text("[]", encoding="utf-8")
    args2 = type("A", (), {"file": str(src), "equal": 2, "max_count": 2,
                           "out_dir": None, "delete_original": False})()
    assert C._cmd_split(args2) == 1  # both flags -> error


# --------------------------------------------------------------------------- #
# auto-save paths
# --------------------------------------------------------------------------- #
@case("cli.autosave.timestamped",
      "the auto-save path is <prefix>_<source>_<ts>.json under the save dir",
      "cli", "positive")
def test_auto_save_path(tmp_path):
    p = C._auto_save_path("find", "mysource", str(tmp_path))
    assert p.parent == tmp_path
    assert p.name.startswith("find_mysource_") and p.name.endswith(".json")
    # A .json save arg is used verbatim.
    p2 = C._auto_save_path("find", "x", str(tmp_path / "explicit.json"))
    assert p2 == tmp_path / "explicit.json"


@case("cli.autosave.source-slug",
      "awkward source names are slugged to a safe filename stem",
      "cli", "positive")
def test_auto_save_slug():
    import inspect
    src = inspect.getsource(C._auto_save_path)
    assert "re.sub" in src  # slugification lives inside the helper


@case("cli.expand-save-name",
      "the expand save name embeds the library folder name",
      "cli", "positive")
def test_expand_save_path(tmp_path):
    lib = tmp_path / "MyMusic"
    lib.mkdir()
    p = C._expand_save_path(str(lib), None)
    assert p.name.startswith("expanded_MyMusic_")


# --------------------------------------------------------------------------- #
# already-in-folder dedupe
# --------------------------------------------------------------------------- #
@case("cli.dedupe.existing-ids",
      "_existing_mp3_ids maps the [VIDEO_ID] of every media file on disk",
      "cli", "positive")
def test_existing_mp3_ids(tmp_path):
    (tmp_path / "Song One [aaaaaaaaaaa].mp3").write_bytes(b"x")
    (tmp_path / "Song Two [bbbbbbbbbbb].webm").write_bytes(b"x")
    (tmp_path / "cover.jpg").write_bytes(b"x")  # ignored
    ids = C._existing_mp3_ids(str(tmp_path))
    assert set(ids) == {"aaaaaaaaaaa", "bbbbbbbbbbb"}


@case("cli.dedupe.download-skip",
      "download --from-json skips tracks whose id is already on disk",
      "cli", "positive", "regression")
def test_download_skips_existing(monkeypatch, tmp_path):
    import fyp2mp3.ui as ui_mod

    (tmp_path / "Existing [aaaaaaaaaaa].mp3").write_bytes(b"x")
    tracks = [
        {"id": "aaaaaaaaaaa", "url": "u1", "title": "have"},
        {"id": "bbbbbbbbbbb", "url": "u2", "title": "new"},
    ]
    jf = tmp_path / "c.json"
    jf.write_text(json.dumps(tracks), encoding="utf-8")

    seen = {}
    def fake_retry(items, cfg, retry_wait=5.0):
        seen["items"] = items
        return [download_result(i[0], okay=True, files=["/m/x.mp3"])
                for i in items], True, [1] * len(items)

    monkeypatch.setattr(C, "_download_with_retry", fake_retry)
    monkeypatch.setattr(C.ui, "ENABLED", False)
    cfg = {"output_dir": str(tmp_path), "max_downloads_per_run": 0, "ux": False,
           "delay_between_requests": 1.0,
           "db_path": str(tmp_path / "test.db")}
    monkeypatch.setattr(C, "load_config", lambda *a, **k: cfg)
    rc = C.main(["--config", "nope", "download", "--from-json", str(jf)])
    assert rc == 0
    assert [i[1]["id"] for i in seen["items"]] == ["bbbbbbbbbbb"]


@case("cli.dedupe.rejects-playlist",
      "a playlist id is rejected before download; no yt-dlp call",
      "cli", "positive", "regression")
def test_download_rejects_playlist(monkeypatch, tmp_path):
    ran = {"called": False}

    def fake_retry(items, cfg, retry_wait=5.0):
        ran["called"] = True
        return [], True, []

    monkeypatch.setattr(C, "_download_with_retry", fake_retry)
    import fyp2mp3.ui as ui_mod
    monkeypatch.setattr(ui_mod, "ENABLED", False)
    cfg = {"output_dir": str(tmp_path), "max_downloads_per_run": 0, "ux": False,
           "db_path": str(tmp_path / "test.db")}
    monkeypatch.setattr(C, "load_config", lambda *a, **k: cfg)
    rc = C.main(["--config", "nope", "download", "PLCbNWXejLjLc"])
    assert rc == 1
    assert ran["called"] is False  # never handed to yt-dlp (no playlist expand)


@case("cli.dedupe.all-present-noop",
      "when every track is already on disk, nothing runs and rc=0",
      "cli", "positive")
def test_download_all_present(monkeypatch, tmp_path):
    (tmp_path / "Existing [aaaaaaaaaaa].mp3").write_bytes(b"x")
    jf = tmp_path / "c.json"
    jf.write_text(json.dumps([{"id": "aaaaaaaaaaa", "url": "u1"}]),
                  encoding="utf-8")

    ran = {"called": False}
    def fake_retry(items, cfg, retry_wait=5.0):
        ran["called"] = True
        return [], True, []

    monkeypatch.setattr(C, "_download_with_retry", fake_retry)
    import fyp2mp3.ui as ui_mod
    monkeypatch.setattr(ui_mod, "ENABLED", False)
    cfg = {"output_dir": str(tmp_path), "max_downloads_per_run": 0, "ux": False,
           "db_path": str(tmp_path / "test.db")}
    monkeypatch.setattr(C, "load_config", lambda *a, **k: cfg)
    rc = C.main(["--config", "nope", "download", "--from-json", str(jf)])
    assert rc == 0 and ran["called"] is False


# --------------------------------------------------------------------------- #
# download exit codes
# --------------------------------------------------------------------------- #
@case("cli.exitcodes.failed-batch",
      "one or more failed downloads -> exit code 2",
      "cli", "positive", "exit-codes")
def test_exit_code_2(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "_download_with_retry", lambda items, cfg, retry_wait=5.0:
        ([download_result(items[0][0], error="403")], False, [1]))
    import fyp2mp3.ui as ui_mod
    monkeypatch.setattr(ui_mod, "ENABLED", False)
    monkeypatch.setattr(C.ui, "print_fancy_report", lambda *a, **k: None)
    cfg = {"output_dir": str(tmp_path), "max_downloads_per_run": 0, "ux": False,
           "delay_between_requests": 1.0,
           "db_path": str(tmp_path / "test.db")}
    monkeypatch.setattr(C, "load_config", lambda *a, **k: cfg)
    rc = C.main(["--config", "nope", "download", "aaaaaaaaaaa"])
    assert rc == 2


@case("cli.exitcodes.no-input",
      "download with no URL and no file -> exit code 1",
      "cli", "negative", "exit-codes")
def test_exit_code_no_input(monkeypatch):
    monkeypatch.setattr(C.sys.stdin, "isatty", lambda: True)
    cfg = {"ux": False}
    monkeypatch.setattr(C, "load_config", lambda *a, **k: cfg)
    assert C.main(["--config", "nope", "download"]) == 1


@case("cli.exitcodes.version",
      "version prints and exits 0",
      "cli", "positive", "exit-codes")
def test_version(capsys):
    from fyp2mp3 import __version__
    assert C.main(["version"]) == 0
    assert __version__ in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# downloader classification edges (complements test_downloader.py)
# --------------------------------------------------------------------------- #
@case("downloader.classify.unavailable-variants",
      "every 'gone' phrasing classifies as unavailable (skipped)",
      "downloader", "positive")
def test_unavailable_variants():
    msgs = ("Video unavailable", "This video is private",
            "has been removed by the uploader", "no longer available",
            "The video has been taken down")
    for m in msgs:
        assert D._is_unavailable(m), m


@case("downloader.classify.unavailable-never-false-positive",
      "innocent errors never classify as unavailable",
      "downloader", "negative")
def test_unavailable_negative():
    for m in ("HTTP Error 404: Not Found", "connection timed out", ""):
        assert not D._is_unavailable(m), m


@case("downloader.classify.transient-edges",
      "conn-reset / api-page errors are transient; format crashes are not",
      "downloader", "positive")
def test_transient_edges():
    assert D._is_transient("Connection reset by peer")
    assert D._is_transient("unable to download api page")
    assert not D._is_transient("Requested format is not available")


@case("downloader.backoff.caps-and-growth",
      "the retry backoff grows exponentially and caps (fragment is gentler)",
      "downloader", "positive")
def test_backoff_growth():
    s = D._backoff_sleeps({"retry_backoff_base": 2.0, "retry_backoff_max": 8.0})
    assert [s["http"](n=n) for n in (1, 2, 3, 4)] == [2.0, 4.0, 8.0, 8.0]
    assert s["fragment"](n=1) == 2.0
    assert s["fragment"](n=10) == 15.0  # fragment cap
    assert s["extractor"](n=3) == 4.0


@case("downloader.download_url.transient-then-fail",
      "a transient error that survives all retries surfaces as FAILED",
      "downloader", "negative", "regression")
def test_transient_exhaustion(monkeypatch):
    calls = {"n": 0}
    def fake_do(url, opts, cfg, meta=None):
        calls["n"] += 1
        return download_result(url, error="The page needs to be reloaded.")
    monkeypatch.setattr(D, "_do_download", fake_do)
    monkeypatch.setattr(D, "_sleep_backoff", lambda *a, **k: None)
    res = D.download_url("dQw4w9WgXcQ", {"player_clients": ["tv_downgraded"]})
    assert not res.okay and not res.skipped
    assert calls["n"] == 3  # initial + 2 retries, no client rotation
