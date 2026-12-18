"""Unit tests for the single atomic YouTube throttle gate (throttle.py).

The gate is the ONE pacing point shared by every request to YouTube's hosts;
these tests pin the default delay, the min/max safety net, the spacing behavior
and the atomic counter of ACTUAL timings, so a batch can never regress into
burst mode nor report misleading stats.
"""
import time

import pytest

from fyp2mp3 import throttle as T

from steps import case


@case("throttle.clamp.default",
      "missing config falls back to the default delay",
      "throttle", "positive")
def test_clamp_uses_default_delay():
    assert T.DEFAULT_DELAY_BETWEEN_REQUESTS == 2.0
    assert T.clamp_delay({}) == 2.0


@case("throttle.clamp.min-floor",
      "a too-small configured delay is clamped to the safety floor",
      "throttle", "positive")
def test_clamp_enforces_minimum_floor():
    assert T.clamp_delay({T.CFG_KEY: 0.001}) == T.MIN_DELAY_BETWEEN_REQUESTS == 1.0


@case("throttle.clamp.max-ceiling",
      "an absurdly large delay is clamped to the safety ceiling",
      "throttle", "positive")
def test_clamp_enforces_maximum_ceiling():
    assert T.clamp_delay({T.CFG_KEY: 9999}) == T.MAX_DELAY_BETWEEN_REQUESTS == 30.0


@case("throttle.clamp.in-range",
      "an in-range configured delay passes through unchanged",
      "throttle", "positive")
def test_clamp_keeps_in_range_value():
    assert T.clamp_delay({T.CFG_KEY: 2.5}) == 2.5


@case("throttle.clamp.invalid",
      "an unparseable delay falls back to the default",
      "throttle", "negative")
def test_clamp_falls_back_on_garbage():
    assert T.clamp_delay({T.CFG_KEY: "banana"}) == 2.0


@case("throttle.gate.no-wait-first",
      "a request made after the delay window elapsed does not wait",
      "throttle", "positive")
def test_first_request_does_not_wait(monkeypatch):
    # If enough time has passed since the last request (incl. process start via
    # reset_gate_stats starting the clock at "now"), the gate returns quickly.
    monkeypatch.setattr(T, "MIN_DELAY_BETWEEN_REQUESTS", 0.0)
    cfg = {T.CFG_KEY: 0.05}
    T.reset_gate_stats()
    time.sleep(0.1)  # let the delay window elapse -> next call need not wait
    t0 = time.monotonic()
    T.guard_youtube_request(cfg)
    assert time.monotonic() - t0 < 0.5


@case("throttle.gate.spaces-consecutive",
      "two consecutive requests are spaced by at least the configured delay",
      "throttle", "positive")
def test_gate_spaces_consecutive_requests(monkeypatch):
    T.reset_gate_stats()
    monkeypatch.setattr(T, "MIN_DELAY_BETWEEN_REQUESTS", 0.0)
    # 0.25s (not 0.05s): the gate only sleeps the *remainder* of the window, so
    # per-call overhead shrinks the measured wait. A delay well above that
    # overhead keeps the elapsed-time assertion valid on slow runners too.
    cfg = {T.CFG_KEY: 0.25}
    T.guard_youtube_request(cfg)  # first call: no wait
    t0 = time.monotonic()
    waited = T.guard_youtube_request(cfg)  # second call must wait ~0.25s
    elapsed = time.monotonic() - t0
    assert waited == 0.25
    assert elapsed >= 0.2, f"gate returned after only {elapsed:.3f}s"
    assert T.gate_stats()["min_gap"] >= 0.25 - 1e-6


@case("throttle.stats.counts-and-waits",
      "the atomic counter records actual request count and wait timings",
      "throttle", "positive")
def test_stats_record_actual_timings(monkeypatch):
    T.reset_gate_stats()
    monkeypatch.setattr(T, "MIN_DELAY_BETWEEN_REQUESTS", 0.0)
    # The reliable invariant is the inter-request gap (>= delay by
    # construction). Measured sleeps may overshoot on a loaded runner, and
    # per-call overhead can shorten the wait, so `avg <= delay` (asserted here
    # before) is not a real contract.
    cfg = {T.CFG_KEY: 0.25}
    time.sleep(0.3)  # let the reset window elapse so the 1st call does not wait
    T.guard_youtube_request(cfg)  # 1st: no wait
    T.guard_youtube_request(cfg)  # 2nd: waits out the rest of the 0.25s window
    s = T.gate_stats()
    assert s["requests"] == 2
    assert s["effective_delay"] == 0.25
    assert s["min_gap"] >= 0.25 - 1e-6
    assert s["max"] >= 0.1  # a real wait was recorded for the 2nd call
    assert s["waited"] >= s["max"]
    assert 0.0 < s["avg"] <= s["max"]


@case("throttle.stats.reset",
      "reset_gate_stats clears the counter",
      "throttle", "positive")
def test_reset_clears_stats(monkeypatch):
    T.reset_gate_stats()
    monkeypatch.setattr(T, "MIN_DELAY_BETWEEN_REQUESTS", 0.0)
    T.guard_youtube_request({T.CFG_KEY: 0.01})
    assert T.gate_stats()["requests"] == 1
    T.reset_gate_stats()
    s = T.gate_stats()
    assert s["requests"] == 0
    assert s["waited"] == 0.0


# --- URL-level gate (yt-dlp urlopen hook) ---------------------------------- #
@case("throttle.url.youtube-hosts",
      "all bot-sensitive YouTube hosts are recognized as YouTube URLs",
      "throttle", "positive")
def test_is_youtube_url_matches_all_yt_hosts():
    for url in (
        "https://www.youtube.com/watch?v=x",
        "https://m.youtube.com/watch?v=x",
        "https://music.youtube.com/",
        "https://www.youtube.com/youtubei/v1/player",
        "https://i.ytimg.com/vi/x/maxresdefault.jpg",
        "https://www.youtube-nocookie.com/embed/x",
        "https://youtu.be/x",
    ):
        assert T.is_youtube_url(url), url


@case("throttle.url.media-cdn-exempt",
      "the googlevideo streaming CDN is NOT gated (fragment bursts are fine)",
      "throttle", "positive", "regression")
def test_is_youtube_url_exempts_media_cdn():
    # Gating the media CDN would pace every DASH/HLS fragment (hundreds per
    # track -> multi-hour stalls). The CDN is not bot-wall surface; media
    # bandwidth is capped by limit_rate instead.
    assert not T.is_youtube_url(
        "https://rr1---sn-abc.googlevideo.com/videoplayback")


@case("throttle.url.foreign-hosts",
      "non-YouTube hosts (challenge-solver repo, pypi) are not YouTube URLs",
      "throttle", "negative")
def test_is_youtube_url_rejects_foreign():
    for url in (
        "https://github.com/yt-dlp/ejs/releases/download/v/s.js",
        "https://objects.githubusercontent.com/pkg",
        "https://pypi.org/simple/yt-dlp-ejs/",
        "https://example.com/",
        "not a url",
        "",
    ):
        assert not T.is_youtube_url(url), url


@case("throttle.url.gate-skips-foreign",
      "guard_url_request waits only for YouTube URLs (0.0 = skipped)",
      "throttle", "positive")
def test_guard_url_request_skips_foreign(monkeypatch):
    monkeypatch.setattr(T, "MIN_DELAY_BETWEEN_REQUESTS", 0.0)
    T.reset_gate_stats()
    cfg = {T.CFG_KEY: 0.01}
    # Foreign request: skipped entirely (no wait, no stat).
    assert T.guard_url_request(cfg, "https://github.com/x/x.js") == 0.0
    s = T.gate_stats()
    assert s["requests"] == 0
    # YouTube request: gated + counted.
    assert T.guard_url_request(cfg, "https://www.youtube.com/watch?v=x") == 0.01
    assert T.gate_stats()["requests"] == 1

# --- explicit inter-download pause (delay_between_downloads_seconds) -------- #
@case("throttle.download-delay.configured",
      "download_delay() reads the configured base + jitter (clamped to bounds)",
      "throttle", "positive")
def test_download_delay_reads_config():
    assert T.download_delay({}) == (0.0, 0.2)
    assert T.download_delay({
        T.DOWNLOAD_DELAY_CFG_KEY: 10.0,
        T.DOWNLOAD_JITTER_CFG_KEY: 0.3,
    }) == (10.0, 0.3)
    # out-of-range values are clamped (never negative / never absurd)
    assert T.download_delay({
        T.DOWNLOAD_DELAY_CFG_KEY: -5,
        T.DOWNLOAD_JITTER_CFG_KEY: 999,
    }) == (0.0, T.MAX_DOWNLOAD_JITTER_SECONDS)
    assert T.download_delay({T.DOWNLOAD_DELAY_CFG_KEY: 9999})[0] == \
        T.MAX_DOWNLOAD_DELAY_SECONDS
    # garbage falls back to the default, never crashes
    assert T.download_delay({T.DOWNLOAD_DELAY_CFG_KEY: "banana"})[0] == 0.0


@case("throttle.download-delay.off-by-default",
      "with no explicit delay the next-download pause is 0.0",
      "throttle", "positive")
def test_next_download_delay_off_by_default():
    assert T.next_download_delay({}) == 0.0


@case("throttle.download-delay.jittered",
      "the next-download pause is drawn from [base-jitter, base+jitter] and "
      "varies between successive draws (never the exact number)",
      "throttle", "positive")
def test_next_download_delay_jittered():
    import random
    rng = random.Random(7)
    cfg = {T.DOWNLOAD_DELAY_CFG_KEY: 10.0,
           T.DOWNLOAD_JITTER_CFG_KEY: 0.3}
    draws = [T.next_download_delay(cfg, rng=rng) for _ in range(40)]
    assert all(9.7 <= d <= 10.3 for d in draws), draws
    # a real drift: not all equal, and not the exact configured number
    assert len(set(round(d, 6) for d in draws)) > 1
    assert any(abs(d - 10.0) > 1e-9 for d in draws)


@case("throttle.download-delay.zero-jitter-exact",
      "jitter=0 makes the pause exactly the configured base",
      "throttle", "positive")
def test_next_download_delay_exact_without_jitter():
    cfg = {T.DOWNLOAD_DELAY_CFG_KEY: 5.0,
           T.DOWNLOAD_JITTER_CFG_KEY: 0.0}
    assert T.next_download_delay(cfg) == 5.0


@case("throttle.download-delay.scripted-rng",
      "a scripted rng proves the exact uniform bounds used",
      "throttle", "positive")
def test_next_download_delay_scripted_rng():
    class Fixed:
        def __init__(self, v): self.v = v
        def uniform(self, a, b):
            self.bounds = (a, b)
            return self.v
    rng = Fixed(9.8)
    cfg = {T.DOWNLOAD_DELAY_CFG_KEY: 10.0,
           T.DOWNLOAD_JITTER_CFG_KEY: 0.2}
    assert T.next_download_delay(cfg, rng=rng) == 9.8
    assert rng.bounds == (9.8, 10.2)
