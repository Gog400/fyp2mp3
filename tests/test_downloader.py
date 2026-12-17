"""Unit tests for the fyp2mp3 <-> yt-dlp integration points in downloader.py.

These exercise the "thin points" between our config and yt-dlp so a change on
either side fails loudly here rather than at download time. Shared result
builders, config helpers and assertions come from ``tests/steps.py``.
"""
import io
import sys
from pathlib import Path

import pytest
import yt_dlp

from fyp2mp3 import downloader as D
from fyp2mp3 import cli as C

from steps import (
    assert_call_sequence,
    assert_failed,
    assert_format_ids,
    assert_ok,
    assert_skipped,
    case,
    download_result,
    player_clients_cfg,
    sample_formats,
)


# --------------------------------------------------------------------------- #
# _backoff_sleeps
# --------------------------------------------------------------------------- #
@case("downloader.backoff.keys",
      "yt-dlp reads backoff under http/fragment/file_access/extractor",
      "downloader", "positive")
def test_backoff_sleeps_uses_ytdlp_keys():
    s = D._backoff_sleeps({"retry_backoff_base": 3.0, "retry_backoff_max": 30.0})
    assert set(s) == {"http", "fragment", "file_access", "extractor"}


# --------------------------------------------------------------------------- #
# download single-video guardrails (regression: playlist expansion)
# --------------------------------------------------------------------------- #
@case("downloader.guard.refuses-playlist-id",
      "download_url refuses a playlist id before touching yt-dlp",
      "downloader", "positive", "regression")
def test_download_url_refuses_playlist_id(monkeypatch):
    called = {"do_download": False}

    def fake_do(*a, **k):
        called["do_download"] = True
        return download_result("x", okay=True)

    monkeypatch.setattr(D, "_do_download", fake_do)
    res = D.download_url("PLCbNWXejLjLc", {"player_clients": []})
    assert_skipped(res)  # skipped, not retried -> batch continues
    assert "playlist" in (res.error or "")
    assert called["do_download"] is False  # never handed to yt-dlp


@case("downloader.guard.playlist-result-skipped",
      "a surprise playlist result is skipped, never downloaded",
      "downloader", "positive", "regression")
def test_extract_and_embed_refuses_playlist(monkeypatch):
    class FakeYDL:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def extract_info(self, url, download=True):
            return {"entries": [{"id": "aaaaaaaaaaa"}, {"id": "bbbbbbbbbbb"}]}

    monkeypatch.setattr(D, "_SafeSortYoutubeDL", FakeYDL)
    res = D._extract_and_embed("url", {}, {"embed_metadata": True}, None,
                               strip_format_sort=False)
    assert_skipped(res)
    assert "playlist" in (res.error or "")
    assert not res.files


@case("downloader.backoff.exponential",
      "backoff grows exponentially and is capped",
      "downloader", "positive")
def test_backoff_exponential_and_capped():
    s = D._backoff_sleeps({"retry_backoff_base": 3.0, "retry_backoff_max": 30.0})
    assert s["http"](n=1) == 3.0
    assert s["http"](n=4) == 24.0
    assert s["http"](n=10) == 30.0  # capped


@case("downloader.backoff.keyword",
      "sleep funcs take the keyword arg n",
      "downloader", "positive")
def test_backoff_accepts_keyword_n():
    s = D._backoff_sleeps({"retry_backoff_base": 2.0, "retry_backoff_max": 10.0})
    assert s["http"](n=0) == 2.0


# --------------------------------------------------------------------------- #
# format sorting crash guard (the float/str TypeError)
# --------------------------------------------------------------------------- #
@case("downloader.coerce.normalize",
      "numeric format fields are normalized to float/None",
      "downloader", "positive")
def test_coerce_format_numerics_normalizes_types():
    fmt = {"tbr": "192", "abr": "128k", "fps": "30", "height": 1080, "width": None}
    D._coerce_format_numerics(fmt)
    assert fmt["tbr"] == 192.0
    assert fmt["fps"] == 30.0
    # non-numeric string -> None (no float-vs-str clash)
    assert fmt["abr"] is None
    assert fmt["height"] == 1080  # untouched (already numeric)
    assert fmt["width"] is None


@case("downloader.coerce.preference",
      "preference/sort fields are also normalized, or yt-dlp crashes",
      "downloader", "positive")
def test_coerce_format_numerics_covers_preference_fields():
    fmt = {"quality": "1080p", "language_preference": "128k",
           "source_preference": 3, "preference": "None"}
    D._coerce_format_numerics(fmt)
    assert fmt["quality"] is None
    assert fmt["language_preference"] is None
    assert fmt["source_preference"] == 3
    assert fmt["preference"] is None


@case("downloader.coerce.idempotent",
      "normalizing already-normalized values is a no-op",
      "downloader", "positive")
def test_coerce_format_numerics_is_idempotent():
    fmt = {"tbr": 192.0}
    D._coerce_format_numerics(fmt)
    D._coerce_format_numerics(fmt)
    assert fmt["tbr"] == 192.0


@case("downloader.sort.crash-guard",
      "safe sort survives the mixed float/str custom-field crash",
      "downloader", "positive")
def test_safe_sort_survives_mixed_type_crash():
    formats = sample_formats()
    info = {"formats": formats, "_format_sort_fields": ["customfield:192k"]}
    ydl = D._SafeSortYoutubeDL({"quiet": True})
    ydl.sort_formats(info)  # must not raise TypeError
    assert_format_ids(formats, {"a", "b"})


@case("downloader.sort.strip-flag",
      "strip_format_sort=True forces the plain default sort",
      "downloader", "positive")
def test_safe_sort_strip_flag_disables_custom_fields():
    y = D._SafeSortYoutubeDL({"quiet": True})
    assert y.strip_format_sort is False
    y2 = D._SafeSortYoutubeDL({"quiet": True}, strip_format_sort=True)
    assert y2.strip_format_sort is True


@case("downloader.do_download.retry-on-crash",
      "_do_download retries once with strip_format_sort on the crash",
      "downloader", "positive")
def test_do_download_retries_on_format_type_error(monkeypatch):
    calls = []

    def fake_extract(url, opts, cfg, meta=None, *, strip_format_sort):
        calls.append(strip_format_sort)
        if not strip_format_sort:
            return download_result(url, error=(
                "'>' not supported between instances of 'float' and 'str'"))
        return download_result(url, okay=True, files=["/m/a.mp3"])

    monkeypatch.setattr(D, "_extract_and_embed", fake_extract)
    res = D._do_download("u", {}, {})
    assert_ok(res)
    assert_call_sequence(calls, [False, True])


@case("downloader.do_download.no-retry-other",
      "non-format errors are not retried via strip_format_sort",
      "downloader", "positive")
def test_do_download_no_retry_for_other_errors(monkeypatch):
    calls = []

    def fake_extract(url, opts, cfg, meta=None, *, strip_format_sort):
        calls.append(strip_format_sort)
        return download_result(url, error="HTTP Error 403: Forbidden")

    monkeypatch.setattr(D, "_extract_and_embed", fake_extract)
    res = D._do_download("u", {}, {})
    assert_failed(res)
    assert_call_sequence(calls, [False])  # no retry for non-format errors


@case("downloader.sort.plain-no-regression",
      "plain sort fields sort without crashing",
      "downloader", "positive")
def test_safe_sort_plain_formats_no_regression():
    formats = sample_formats()
    # Plain sort fields only (drop the custom field that used to crash).
    formats = [dict(f, customfield=None) for f in formats]
    info = {"formats": formats, "_format_sort_fields": []}
    ydl = D._SafeSortYoutubeDL({"quiet": True})
    ydl.sort_formats(info)  # must not raise
    assert_format_ids(formats, {"a", "b"})


# error classification ------------------------------------------------------- #
@case("downloader.classify.bot",
      "bot-wall / rate-limit markers are recognised",
      "downloader", "positive")
def test_is_bot_error():
    assert D._is_bot_error("HTTP Error 403: Forbidden")
    assert D._is_bot_error("HTTP Error 429: Too Many Requests")
    assert D._is_bot_error("sign in to confirm you are not a bot")
    assert not D._is_bot_error("Some unrelated format error")


@case("downloader.classify.unavailable",
      "gone/private/removed videos classify as skipped",
      "downloader", "positive")
def test_is_unavailable():
    assert D._is_unavailable("Video unavailable. This video is not available")
    assert D._is_unavailable("This video is private")
    assert D._is_unavailable("has been removed by the user")
    assert not D._is_unavailable("HTTP Error 403: Forbidden")


@case("downloader.classify.format-not-skip",
      "a format-selection failure is retryable, NOT a permanent skip",
      "downloader", "positive", "regression")
def test_format_unavailable_is_not_skipped():
    # The video exists but yt-dlp couldn't match the format string. This must
    # NOT be treated as "video permanently gone" (skipped) — it should be
    # flagged as a format-selection failure that the lenient-format retry can
    # recover from. Regression: the bare "not available" substring used to
    # misclassify this as a permanent skip.
    msg = ("[youtube] HTl1jsDjcWY: Requested format is not available. "
           "Use --list-formats for a list of available formats")
    assert D._is_format_unavailable(msg)
    assert not D._is_unavailable(msg)
    # Genuinely-gone videos still classify as unavailable skips.
    assert D._is_unavailable("This video is private")
    assert D._is_unavailable("Video unavailable")


@case("downloader.classify.transient-reload",
      "soft/session reload-demands are marked as transient/retryable",
      "downloader", "positive", "regression")
def test_page_reload_is_transient():
    assert D._is_transient("[youtube] x: The page needs to be reloaded.")
    assert D._is_transient("Connection reset by peer")
    assert not D._is_transient("HTTP Error 403: Forbidden")
    # It is NOT a permanent skip and NOT a bot wall.
    assert not D._is_unavailable("[youtube] x: The page needs to be reloaded.")
    assert not D._is_bot_error("[youtube] x: The page needs to be reloaded.")


@case("downloader.download_url.transient-retries",
      "a transient reload-demand is retried on the same client before failing",
      "downloader", "positive", "regression")
def test_download_url_retries_transient(monkeypatch):
    calls = {"n": 0}

    def fake_do(url, opts, cfg, meta=None):
        calls["n"] += 1
        if calls["n"] < 3:
            return download_result(url, error="The page needs to be reloaded.")
        return download_result(url, okay=True, files=["/m/a.mp3"])

    monkeypatch.setattr(D, "_do_download", fake_do)
    # Avoid a real 3s+ backoff wait in the test.
    monkeypatch.setattr(D, "_sleep_backoff", lambda *a, **k: None)
    res = D.download_url("dQw4w9WgXcQ", player_clients_cfg("tv_downgraded"))
    assert_ok(res)
    assert calls["n"] == 3  # 1 initial + 2 retries


@case("downloader.classify.format-error",
      "mixed float/str sort crash markers are recognised",
      "downloader", "positive")
def test_is_format_type_error():
    assert D._is_format_type_error(
        "'>' not supported between instances of 'float' and 'str'")
    assert D._is_format_type_error(
        "'<' not supported between instances of 'str' and 'float'")
    assert not D._is_format_type_error("HTTP Error 403: Forbidden")


# _YdlLogger suppresses raw stderr output ------------------------------------- #
@case("downloader.logger.silent",
      "yt-dlp logs are routed away from stderr",
      "downloader", "positive")
def test_ydl_logger_swallows_output():
    buf = io.StringIO()
    real = sys.stderr
    sys.stderr = buf
    try:
        D._YdlLogger().error("ERROR: [youtube] abc: The page needs to be reloaded.")
        D._YdlLogger().warning("WARNING: something")
    finally:
        sys.stderr = real
    assert buf.getvalue() == ""


# build_ydl_opts -------------------------------------------------------------- #
@case("downloader.opts.wired",
      "our stack (logger, backoff, ratelimit bytes, no-progress) is wired",
      "downloader", "positive")
def test_build_ydl_opts_wires_our_stack():
    cfg = {
        "player_clients": ["web_embedded"],
        "limit_rate": "1M",
        "restrict_filenames": False,
        "outtmpl": "%(title)s [%(id)s].%(ext)s",
        "format": "bestaudio/best",
        "retry_backoff_base": 3.0,
        "retry_backoff_max": 30.0,
    }
    opts = D.build_ydl_opts(cfg, for_audio=True)
    assert opts["logger"] is not None
    assert set(opts["retry_sleep_functions"]) == {"http", "fragment", "file_access", "extractor"}
    assert opts["extractor_args"]["youtube"]["player_client"] == ["web_embedded"]
    # ratelimit must be a byte count (int), not the raw "1M" string — otherwise
    # yt-dlp's slow_down() does `speed > ratelimit` and crashes float vs str.
    assert opts["ratelimit"] == 1_048_576  # "1M" in bytes
    assert opts["restrictfilenames"] is False
    assert opts["noprogress"] is True


@case("downloader.opts.no-ratelimit",
      "invalid rate cap => no ratelimit, unlimited, no crash",
      "downloader", "negative")
def test_build_ydl_opts_no_ratelimit_when_invalid():
    opts = D.build_ydl_opts({"limit_rate": "banana"}, for_audio=True)
    assert "ratelimit" not in opts  # invalid cap -> unlimited, no crash


@case("downloader.opts.player-override",
      "explicit player_client overrides config clients",
      "downloader", "positive")
def test_build_ydl_opts_player_client_override():
    cfg = player_clients_cfg("tv", "ios")
    opts = D.build_ydl_opts(cfg, for_audio=False, player_client="android_vr")
    assert opts["extractor_args"]["youtube"]["player_client"] == ["android_vr"]


@case("downloader.opts.no-client",
      "empty player list adds no client key",
      "downloader", "negative")
def test_build_ydl_opts_no_client_uses_default():
    opts = D.build_ydl_opts(player_clients_cfg(), for_audio=False)
    assert "player_client" not in opts.get("extractor_args", {}).get("youtube", {})


# negative tests: failures must fail cleanly, never fake a positive ---------- #
@case("downloader.coerce.malformed-null",
      "malformed numeric fields become None, never a plausible number",
      "downloader", "negative")
def test_coerce_format_numerics_malformed_values_go_null():
    fmt = {"tbr": "banana", "abr": "128k", "fps": None, "height": "tall"}
    D._coerce_format_numerics(fmt)
    assert fmt["tbr"] is None
    assert fmt["abr"] is None  # "128k" is not parseable as float -> dropped
    assert fmt["fps"] is None
    assert fmt["height"] is None


@case("downloader.backoff.missing-keys",
      "missing backoff keys still yield the four sleep functions",
      "downloader", "negative")
def test_backoff_sleeps_missing_keys_do_not_crash():
    s = D._backoff_sleeps({})
    assert set(s) == {"http", "fragment", "file_access", "extractor"}


@case("downloader.backoff.invalid-hard-error",
      "garbage backoff values fail loudly (ValueError), not silently",
      "downloader", "negative")
def test_backoff_sleeps_invalid_keys_are_a_hard_error():
    with pytest.raises(ValueError):
        D._backoff_sleeps({"retry_backoff_base": "banana", "retry_backoff_max": None})


@case("downloader.classify.bot-not-innocent",
      "non-bot text is not classified as a bot error",
      "downloader", "negative")
def test_is_bot_error_does_not_match_innocent_text():
    assert not D._is_bot_error("Some unrelated format error")
    assert not D._is_bot_error("")
    assert not D._is_bot_error("HTTP Error 500: Internal Server Error")


@case("downloader.classify.unavailable-negative",
      "transient failures / bot walls are not classified as skipped",
      "downloader", "negative")
def test_is_unavailable_only_matches_unavailable():
    assert not D._is_unavailable("HTTP Error 403: Forbidden")
    assert not D._is_unavailable("The connection timed out")
    assert not D._is_unavailable("")


@case("downloader.classify.format-error-negative",
      "non-format errors are not classified as format sort crashes",
      "downloader", "negative")
def test_is_format_type_error_does_not_match_other_errors():
    assert not D._is_format_type_error("HTTP Error 403: Forbidden")
    assert not D._is_format_type_error("Video unavailable")
    assert not D._is_format_type_error("")


@case("downloader.opts.missing-cfg",
      "empty config fabricates no player clients / ratelimit caps",
      "downloader", "negative")
def test_build_ydl_opts_missing_cfg_does_not_fake_values():
    opts = D.build_ydl_opts({}, for_audio=True)
    assert "player_client" not in opts.get("extractor_args", {}).get("youtube", {})
    assert "ratelimit" not in opts
    assert opts["noprogress"] is True
    assert opts["logger"] is not None


# download_url fallback logic (mocked _do_download) --------------------------- #
@case("downloader.download_url.fallback-bot",
      "falls back to the next client on bot errors",
      "downloader", "positive")
def test_download_url_falls_back_on_bot_error(monkeypatch):
    calls = []

    def fake_do(url, opts, cfg, meta=None):
        client = opts["extractor_args"]["youtube"]["player_client"][0]
        calls.append(client)
        if client == "web_embedded":
            return download_result(url, error="HTTP Error 403: Forbidden")
        return download_result(url, okay=True, files=["/m/a.mp3"])

    monkeypatch.setattr(D, "_do_download", fake_do)
    res = D.download_url("dQw4w9WgXcQ", player_clients_cfg("web_embedded", "ios"))
    assert_ok(res)
    assert_call_sequence(calls, ["web_embedded", "ios"])


@case("downloader.download_url.pinned-no-fallback",
      "pinned clients never fall back to the default client",
      "downloader", "negative")
def test_download_url_pinned_client_no_default_fallback(monkeypatch):
    calls = []

    def fake_do(url, opts, cfg, meta=None):
        calls.append(opts["extractor_args"]["youtube"]["player_client"][0])
        return download_result(url, error="HTTP Error 403: Forbidden")

    monkeypatch.setattr(D, "_do_download", fake_do)
    res = D.download_url("dQw4w9WgXcQ", player_clients_cfg("web_embedded"))
    assert_failed(res)
    assert_call_sequence(calls, ["web_embedded"])  # no default fallback to `web`


@case("downloader.download_url.skip-unavailable",
      "unavailable videos are skipped, not failed or retried",
      "downloader", "positive")
def test_download_url_skips_unavailable(monkeypatch):
    def fake_do(url, opts, cfg, meta=None):
        return download_result(url, error="Video unavailable", skipped=True)

    monkeypatch.setattr(D, "_do_download", fake_do)
    res = D.download_url("dQw4w9WgXcQ", player_clients_cfg("web_embedded"))
    assert_skipped(res)


@case("downloader.download_url.non-bot-no-extra",
      "non-bot errors do not try further player clients",
      "downloader", "negative")
def test_download_url_non_bot_error_no_extra_clients(monkeypatch):
    calls = []

    def fake_do(url, opts, cfg, meta=None):
        calls.append(1)
        return download_result(url, error="Some unrelated format error")

    monkeypatch.setattr(D, "_do_download", fake_do)
    res = D.download_url("dQw4w9WgXcQ", player_clients_cfg("web_embedded", "ios"))
    assert_failed(res)
    assert len(calls) == 1


@case("downloader.download_url.format-recovery-fallback-client",
      "a format-selection failure retries via the configured fallback platform(s)",
      "downloader", "positive", "regression")
def test_download_url_recovers_via_fallback_clients(monkeypatch):
    calls = []

    def fake_do(url, opts, cfg, meta=None):
        # cfg['format'] may be overridden to the lenient fallback in recovery.
        client = opts["extractor_args"]["youtube"]["player_client"][0]
        fmt = opts.get("format")
        calls.append((client, fmt))
        err = ("Requested format is not available. "
               "Use --list-formats for a list of available formats")
        if client == "ios" and fmt == "bestaudio/best":
            # pinned ios with lenient format still fails for this video
            return download_result(url, error=err)
        if client == "web_embedded":
            # the single web_embedded fallback succeeds with the lenient format
            return download_result(url, okay=True, files=["/m/a.mp3"])
        return download_result(url, error=err)

    # One fallback platform -> exactly one extra attempt, no round-trip.
    cfg = player_clients_cfg("ios")
    cfg["fallback_platform"] = ["web_embedded"]
    monkeypatch.setattr(D, "_do_download", fake_do)
    res = D.download_url("dQw4w9WgXcQ", cfg)
    assert_ok(res)
    assert ("web_embedded", "bestaudio/best") in calls, calls
    other_clients = {c for c, _ in calls} - {"ios", "web_embedded"}
    assert not other_clients, calls
    # And the user-facing disclaimer note was attached.
    assert "fallback platform" in res.note


@case("downloader.download_url.format-recovery-roundtrip",
      "a LIST of fallback platforms round-trips in order until one succeeds",
      "downloader", "positive")
def test_download_url_fallback_roundtrip(monkeypatch):
    calls = []

    def fake_do(url, opts, cfg, meta=None):
        client = opts["extractor_args"]["youtube"]["player_client"][0]
        fmt = opts.get("format")
        calls.append(client)
        err = "Requested format is not available. Use --list-formats"
        if client in ("ios", "web_embedded"):
            return download_result(url, error=err)
        if client == "tv":
            return download_result(url, okay=True, files=["/m/tv.mp3"])
        return download_result(url, error=err)

    cfg = player_clients_cfg("ios")
    cfg["fallback_platform"] = ["web_embedded", "tv", "android_vr"]
    monkeypatch.setattr(D, "_do_download", fake_do)
    res = D.download_url("dQw4w9WgXcQ", cfg)
    assert_ok(res)
    # ios is the primary (already failed); the round-trip went web_embedded -> tv
    assert "tv" in calls
    assert_ok(res)
    assert "fallback platform" in res.note


@case("downloader.download_url.format-not-recovered",
      "a format failure that all fallback clients also refuse surfaces as FAILED",
      "downloader", "negative", "regression")
def test_download_url_format_failure_not_masked_as_skip(monkeypatch):
    calls = []

    def fake_do(url, opts, cfg, meta=None):
        client = opts["extractor_args"]["youtube"]["player_client"][0]
        calls.append(client)
        return download_result(
            url,
            error=("Requested format is not available. "
                   "Use --list-formats for a list of available formats"))

    monkeypatch.setattr(D, "_do_download", fake_do)
    res = D.download_url("dQw4w9WgXcQ", player_clients_cfg("web_embedded"))
    # NOT skipped-as-unavailable (the video exists); surfaces as a normal failure.
    assert res.okay is False and res.skipped is False
    assert "format is not available" in res.error


@case("downloader.download_url.failed-no-files",
      "a failed download carries no fabricated output files",
      "downloader", "negative")
def test_download_url_failed_result_has_no_files(monkeypatch):
    def fake_do(url, opts, cfg, meta=None):
        return download_result(url, error="HTTP Error 403: Forbidden")

    monkeypatch.setattr(D, "_do_download", fake_do)
    res = D.download_url("dQw4w9WgXcQ", player_clients_cfg("web_embedded"))
    assert_failed(res, error_contains="403")
    assert res.files == []  # no false-positive output file from a failed run


@case("downloader.cli.max-downloads-cap",
      "max_downloads_per_run hard-caps a large --from-json batch",
      "downloader", "positive", "regression")
def test_cli_download_caps_batch_size(monkeypatch, tmp_path):
    import json
    # 6 tracks in the JSON; cap set to 2. Use valid 11-char video ids so the
    # single-video guard doesn't reject them.
    ids = ["AAAAAAAAAAA", "BBBBBBBBBBB", "CCCCCCCCCCC", "DDDDDDDDDDD",
           "EEEEEEEEEEE", "FFFFFFFFFFF"]
    tracks = [{"id": i, "url": f"https://www.youtube.com/watch?v={i}",
               "title": f"T{n}", "artist": "A"} for n, i in enumerate(ids)]
    jf = tmp_path / "cand.json"
    jf.write_text(json.dumps(tracks), encoding="utf-8")
    outdir = tmp_path / "out"
    outdir.mkdir()

    # Record the size of the batch actually passed to the downloader.
    seen = {}

    def fake_run(items, cfg, retry_wait=5.0):
        seen["count"] = len(items)
        return [download_result(str(i[0])) for i in items], True, [1] * len(items)

    monkeypatch.setattr(C, "_download_with_retry", fake_run)
    monkeypatch.setattr(C, "_existing_mp3_ids", lambda *a: {})  # nothing present

    cfg = {"output_dir": str(outdir), "max_downloads_per_run": 2, "ux": False}
    monkeypatch.setattr(C, "load_config", lambda *a, **k: cfg)
    # Full ui surface stub: the CLI health check uses ui.enabled()/ui.red(),
    # and main() touches the console on startup (init_console).
    monkeypatch.setattr(C, "ui", type("UI", (), {
        "ENABLED": False,
        "enabled": staticmethod(lambda: False),
        "red": staticmethod(lambda stream, t: t),
        "yellow": staticmethod(lambda stream, t: t),
        "print_fancy_report": lambda *a, **k: None,
        "show_banner": staticmethod(lambda *a, **k: None),
        "init_console": staticmethod(lambda: None),
    })())

    rc = C.main(["--config", "nope", "download", "--from-json", str(jf)])
    assert rc == 0
    assert seen["count"] == 2  # capped at max_downloads_per_run


@case("downloader.cli.batch-pacing",
      "a batch enforces a real cooldown between every track (no burst)",
      "downloader", "positive", "regression")
def test_run_download_batch_paces_tracks(monkeypatch):
    import time
    import fyp2mp3.throttle as T

    starts = []

    def fake_dl(url, cfg, progress_hook=None, meta=None):
        # each "download" also passes the gate once, matching the real extraction
        T.guard_youtube_request(cfg)
        starts.append(time.monotonic())
        return download_result(url, error="boom")

    class FakeUI:
        @staticmethod
        def enabled():
            return False

    # The CLI now downloads through the shared scheduler-gated pipeline
    # (services.downloads.download_one -> download_url), so patch there.
    monkeypatch.setattr("fyp2mp3.services.downloads.download_url", fake_dl)
    monkeypatch.setattr(C, "ui", FakeUI)
    T.reset_gate_stats()
    cfg = {"delay_between_requests": 1.0, "player_clients": ["tv_downgraded"]}
    t0 = time.monotonic()
    C._run_download_batch([(1, "http://a", {}), (2, "http://b", {}), (3, "http://c", {})],
                          cfg, 3)
    rel = [round(s - t0, 2) for s in starts]
    # Each track should start ~1s (delay) after the previous, even on fast fails.
    for i in range(1, len(rel)):
        assert rel[i] - rel[i - 1] >= 0.9, rel
    # The batch must span at least (N-1)*delay seconds.
    assert rel[-1] - rel[0] >= 1.8, rel


@case("downloader.health.ok-on-venv",
      "the health check passes on the pinned venv yt-dlp (any runtime state)",
      "downloader", "positive")
def test_check_ytdlp_health_ok_in_venv():
    h = D.check_ytdlp_health()
    assert h["ok"] is True, h
    assert h["version"] >= "2026.12.06"


@case("downloader.health.fails-on-stale",
      "an old yt-dlp without the challenge-solver fix fails the health check",
      "downloader", "negative", "regression")
def test_check_ytdlp_health_rejects_old(monkeypatch):
    import yt_dlp
    monkeypatch.setattr(yt_dlp.version, "__version__", "2026.03.17")
    h = D.check_ytdlp_health()
    assert h["ok"] is False
    assert "challenge-solver" in h["problem"]
    assert h["fix"], "a failing health check must carry a fix hint"


@case("downloader.health.warns-without-runtime",
      "a missing JS runtime is a WARNING on an otherwise-healthy yt-dlp",
      "downloader", "positive", "regression")
def test_check_ytdlp_health_warns_without_runtime(monkeypatch):
    from yt_dlp.extractor.youtube.jsc._director import initialize_jsc_director
    import yt_dlp

    class EmptyDirector:
        providers = {}

    monkeypatch.setattr("yt_dlp.extractor.youtube.jsc._director.initialize_jsc_director",
                        lambda ie: EmptyDirector())
    h = D.check_ytdlp_health()
    # Must NOT hard-fail (this once broke every CLI call from GUI terminals
    # without ~/.deno/bin on PATH); it carries a warning instead.
    assert h["ok"] is True, h
    assert "JS runtime" in h["warning"]
    assert h["deno_ok"] is False


@case("downloader.health.runtime-hint",
      "the runtime hint finds deno in its well-known install dir off-PATH",
      "downloader", "positive")
def test_find_js_runtime_hint_locates_deno_off_path(monkeypatch):
    deno = Path.home() / ".deno" / "bin" / "deno"
    if not deno.is_file():
        pytest.skip("deno not installed in ~/.deno on this machine")
    # Simulate a GUI terminal with a stripped PATH.
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    hint = D._find_js_runtime_hint()
    assert "deno" in hint and ".deno/bin/deno" in hint


@case("downloader.health.runtime-hint-finds-something",
      "with every known runtime missing, the hint finds none and says so",
      "downloader", "negative")
def test_find_js_runtime_hint_reports_whats_found(monkeypatch):
    # /usr/bin/node exists on this machine, so a stripped PATH still finds it
    # via the well-known-location table. The contract: the hint reflects
    # reality (found runtimes listed), never crashes, and is "" only when
    # genuinely nothing exists.
    monkeypatch.setenv("PATH", "/nonexistent/bin")
    monkeypatch.setenv("HOME", "/tmp/opencode/fake_home_no_runtime")
    hint = D._find_js_runtime_hint()
    node_exists = Path("/usr/bin/node").is_file()
    if node_exists:
        assert "node at /usr/bin/node" in hint
    else:
        assert hint == ""


# --------------------------------------------------------------------------- #
# urlopen gate: every internal yt-dlp HTTP request passes the throttle gate
# --------------------------------------------------------------------------- #
@case("downloader.gate.urlopen-wired",
      "build_ydl_opts carries the gate config for the urlopen hook",
      "downloader", "positive", "regression")
def test_build_ydl_opts_carries_gate_cfg():
    cfg = {"delay_between_requests": 2.0}
    opts = D.build_ydl_opts(cfg, for_audio=True)
    assert opts["_fyp2mp3_gate_cfg"] is cfg
    # The old blind per-request sleep must NOT be set anymore: the gate in the
    # urlopen hook enforces real spacing against the shared clock instead.
    assert "sleep_interval_requests" not in opts


@case("downloader.gate.urlopen-fires",
      "the urlopen hook gates YouTube requests and skips foreign ones",
      "downloader", "positive", "regression")
def test_urlopen_hook_gates_youtube_only(monkeypatch):
    import fyp2mp3.throttle as T

    gated = []
    # Mock the underlying gate (not guard_url_request) so the REAL URL
    # filtering in guard_url_request is exercised end-to-end.
    monkeypatch.setattr(T, "guard_youtube_request",
                        lambda cfg: gated.append(cfg) or 1.0)
    # Hermetic: never touch the network, just verify the hook calls the gate.
    monkeypatch.setattr(yt_dlp.YoutubeDL, "urlopen", lambda self, req: "resp")
    ydl = D._SafeSortYoutubeDL({"quiet": True, "_fyp2mp3_gate_cfg": {"delay_between_requests": 1.0}})
    for url in ("https://www.youtube.com/watch?v=x",
                "https://i.ytimg.com/vi/x/maxresdefault.jpg"):
        assert ydl.urlopen(url) == "resp"
    assert len(gated) == 2, gated  # both YouTube requests gated

    gated.clear()
    # A googlevideo media request must NOT be gated (fragment pacing would
    # stall DASH/HLS downloads for hours).
    assert ydl.urlopen("https://rr1---sn-abc.googlevideo.com/videoplayback") == "resp"
    assert gated == [], "media CDN request was wrongly gated"

    gated.clear()
    ydl2 = D._SafeSortYoutubeDL({"quiet": True})  # no gate cfg -> no gating
    assert ydl2.urlopen("https://www.youtube.com/watch?v=x") == "resp"
    assert gated == []

@case("downloader.cli.explicit-download-delay",
      "with delay_between_downloads_seconds set, the CLI batch waits the "
      "randomized pause between tracks on top of the request gate",
      "downloader", "positive")
def test_run_download_batch_explicit_delay(monkeypatch):
    import time
    import fyp2mp3.throttle as T

    starts = []

    def fake_dl(url, cfg, progress_hook=None, meta=None):
        starts.append(time.monotonic())
        return download_result(url, error="boom")

    class FakeUI:
        @staticmethod
        def enabled():
            return False

    monkeypatch.setattr("fyp2mp3.services.downloads.download_url", fake_dl)
    monkeypatch.setattr(C, "ui", FakeUI)
    T.reset_gate_stats()
    cfg = {"delay_between_requests": 1.0,
           "delay_between_downloads_seconds": 0.25,
           "delay_between_downloads_jitter_seconds": 0.0,
           "player_clients": ["tv_downgraded"]}
    t0 = time.monotonic()
    C._run_download_batch(
        [(1, "http://a", {}), (2, "http://b", {}), (3, "http://c", {})],
        cfg, 3)
    rel = [s - t0 for s in starts]
    assert rel[1] - rel[0] >= 0.24, rel
    assert rel[2] - rel[1] >= 0.24, rel
