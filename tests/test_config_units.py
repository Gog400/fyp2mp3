"""Config-layer unit tests beyond the pinned defaults: schema coercion,
layering precedence (file < env < overrides), path expansion and the
deep-merge behavior.
"""
import pytest

from fyp2mp3.config import DEFAULT_CONFIG, CONFIG_SCHEMA, load_config, _merge_deep

from steps import case


@case("config.layer.file-then-env-then-override",
      "config file < FYP2MP3_* env < programmatic overrides (highest wins)",
      "config", "positive", "layering")
def test_layer_precedence(monkeypatch, tmp_path):
    conf = tmp_path / "c.yaml"
    conf.write_text("delay_between_requests: 3.0\nlimit_rate: \"2M\"\n",
                    encoding="utf-8")
    monkeypatch.setenv("FYP2MP3_CONFIG", str(conf))
    monkeypatch.setenv("FYP2MP3_DELAY_BETWEEN_REQUESTS", "5.0")  # env beats file
    cfg = load_config()
    assert cfg["delay_between_requests"] == 5.0
    assert cfg["limit_rate"] == "2M"  # from file (no env/override)
    # Overrides beat everything.
    cfg2 = load_config(overrides={"delay_between_requests": 9.0})
    assert cfg2["delay_between_requests"] == 9.0


@case("config.schema.covers-defaults",
      "every DEFAULT_CONFIG key has a schema entry (env-overridable)",
      "config", "positive", "schema")
def test_schema_covers_defaults():
    missing = set(DEFAULT_CONFIG) - set(CONFIG_SCHEMA)
    assert not missing, f"no env coercion for: {missing}"


@case("config.schema.list-from-comma",
      "list-typed values accept 'a,b' comma strings (player_clients etc.)",
      "config", "positive", "schema")
def test_list_comma_coercion(monkeypatch):
    monkeypatch.delenv("FYP2MP3_CONFIG", raising=False)
    monkeypatch.setenv("FYP2MP3_PLAYER_CLIENTS", "ios,tv, android_vr")
    monkeypatch.setenv("FYP2MP3_FALLBACK_PLATFORM", "tv")
    cfg = load_config()
    assert cfg["player_clients"] == ["ios", "tv", "android_vr"]
    assert cfg["fallback_platform"] == ["tv"]


@case("config.schema.bool-coercion",
      "bool env values accept 1/true/yes/on and reject everything else",
      "config", "positive", "schema")
def test_bool_coercion(monkeypatch):
    monkeypatch.delenv("FYP2MP3_CONFIG", raising=False)
    for val, want in (("1", True), ("true", True), ("YES", True), ("on", True),
                      ("0", False), ("false", False), ("banana", False)):
        monkeypatch.setenv("FYP2MP3_EMBED_METADATA", val)
        assert load_config()["embed_metadata"] is want, val


@case("config.paths.tilde-expanded",
      "~ in output_dir / cookies_file / cookies_from_browser is expanded",
      "config", "positive", "paths")
def test_tilde_expansion(monkeypatch):
    monkeypatch.delenv("FYP2MP3_CONFIG", raising=False)
    monkeypatch.setenv("FYP2MP3_OUTPUT_DIR", "~/Music/sub")
    monkeypatch.setenv("FYP2MP3_COOKIES_FROM_BROWSER", "chromium:~/snap/x/Default")
    cfg = load_config()
    import os
    assert cfg["output_dir"] == os.path.expanduser("~/Music/sub")
    assert cfg["cookies_from_browser"].startswith("chromium:")
    assert "~" not in cfg["cookies_from_browser"].split(":", 1)[1]


@case("config.merge.deep",
      "_merge_deep merges nested dicts instead of replacing them",
      "config", "positive")
def test_merge_deep():
    base = {"a": {"x": 1, "y": 2}, "flat": 0}
    _merge_deep(base, {"a": {"y": 3, "z": 4}, "flat": 9})
    assert base == {"a": {"x": 1, "y": 3, "z": 4}, "flat": 9}


@case("config.defaults.immutable-via-merge",
      "loading config with overrides never mutates DEFAULT_CONFIG",
      "config", "negative", "regression")
def test_defaults_immutable(monkeypatch):
    monkeypatch.setenv("FYP2MP3_CONFIG", "/nonexistent.yaml")
    snapshot = dict(DEFAULT_CONFIG)
    load_config(overrides={"player_clients": ["weird"], "limit_rate": "99M"})
    assert DEFAULT_CONFIG == snapshot
