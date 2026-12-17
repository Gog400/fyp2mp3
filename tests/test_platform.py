"""Cross-platform packaging tests: state locations, ffmpeg discovery, the
web launcher, and config auto-discovery.

These stay OS-agnostic: they assert *shape* (absolute, app-named paths; a
source checkout keeping its in-repo DB) rather than hard-coded OS paths, so the
suite passes on Windows, macOS and Linux.
"""
import os
from pathlib import Path

import pytest

from fyp2mp3 import config, db, ffmpeg, paths

from steps import case


@case("platform.paths.source-root",
      "a source checkout is detected and keeps the DB inside the repo",
      "platform", "positive")
def test_source_root_and_db():
    root = paths.source_root()
    assert root is not None, "src/ layout should be detected as a checkout"
    assert (root / "pyproject.toml").is_file()
    # `paths.default_db_path` is the cross-platform default; `db.default_db_path`
    # simply delegates to it (the suite patches the latter for hermeticity).
    assert paths.default_db_path() == root / "fyp2mp3.db"


@case("platform.paths.user-dirs",
      "per-user data/config/cache dirs are absolute and app-named",
      "platform", "positive")
def test_user_dirs():
    for fn in (paths.user_data_dir, paths.user_config_dir, paths.user_cache_dir):
        p = fn()
        assert p.is_absolute()
        assert paths.APP_NAME in str(p).lower().replace("\\", "/")


@case("platform.paths.config-candidates",
      "config.yaml is looked up in the cwd, the checkout and the user dir",
      "platform", "positive")
def test_config_candidates(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cands = paths.config_candidates()
    assert cands[0] == Path.cwd() / "config.yaml"
    assert paths.user_config_dir() / "config.yaml" in cands


@case("platform.paths.installed-db-is-per-user",
      "without a checkout the default DB moves to the user data dir",
      "platform", "positive")
def test_installed_db_path(monkeypatch):
    monkeypatch.setattr(paths, "source_root", lambda: None)
    assert paths.default_db_path() == paths.user_data_dir() / "fyp2mp3.db"


@case("platform.ffmpeg.discovery",
      "ffmpeg discovery never raises and honours PATH first",
      "platform", "positive")
def test_ffmpeg_discovery(monkeypatch):
    # A fake PATH hit must win over the optional bundled binary.
    monkeypatch.setattr("shutil.which", lambda name: f"/fake/{name}"
                        if name == "ffmpeg" else None)
    assert ffmpeg.find_ffmpeg() == "/fake/ffmpeg"
    assert "install" in ffmpeg.ffmpeg_missing_help().lower() or \
        "winget" in ffmpeg.ffmpeg_missing_help().lower()


@case("platform.cli.web-command",
      "`fyp2mp3 web` parses and opens the browser by default",
      "platform", "positive")
def test_web_command_parses():
    from fyp2mp3 import cli
    p = cli.build_parser()
    args = p.parse_args(["web"])
    assert args.command == "web" and args.open_browser is True
    assert p.parse_args(["web", "--no-open"]).open_browser is False
    api = p.parse_args(["api"])
    assert api.command == "api" and api.open_browser is False
    assert hasattr(cli, "web_main")


@case("platform.config.cwd-discovery",
      "a config.yaml in the working directory is picked up automatically",
      "platform", "positive", "config")
def test_config_cwd_discovery(tmp_path, monkeypatch):
    monkeypatch.delenv("FYP2MP3_CONFIG", raising=False)
    (tmp_path / "config.yaml").write_text("limit_rate: 7M\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert config.load_config()["limit_rate"] == "7M"


@case("platform.package.web-assets",
      "the SPA ships inside the package (no source checkout needed)",
      "platform", "positive", "web")
def test_web_assets_are_packaged():
    pkg = Path(paths.__file__).resolve().parent
    for name in ("index.html", "app.js", "app.helpers.js", "github-mark.svg",
                 os.path.join("vendor", "g6.min.js"),
                 os.path.join("vendor", "dagre.min.js")):
        assert (pkg / "web" / name).is_file(), f"missing packaged asset: {name}"
