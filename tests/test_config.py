"""Unit tests for config loading and defaults."""
from fyp2mp3.config import DEFAULT_CONFIG, load_config

from steps import (
    RELIABILITY_DEFAULTS,
    assert_cfg_no_fake_default,
    assert_example_yaml_has,
    assert_reliability_defaults,
    case,
    env_override_cfg,
    invalid_cfg_env,
)


@case("config.reliability.defaults",
      "reliability-oriented config knobs keep their pinned defaults",
      "config", "positive")
def test_defaults_for_reliability(monkeypatch):
    # Isolate from any repo-local config.yaml so we truly test the code defaults.
    monkeypatch.setenv("FYP2MP3_CONFIG", "/nonexistent/defaults.yaml")
    assert_reliability_defaults(load_config())


@case("config.env.overrides",
      "FYP2MP3_* env overrides are applied",
      "config", "positive")
def test_env_overrides(monkeypatch):
    env_override_cfg(monkeypatch, limit_rate="5M", player_clients="ios,tv")
    cfg = load_config()
    assert cfg["limit_rate"] == "5M"
    assert cfg["player_clients"] == ["ios", "tv"]


@case("config.example.consistency",
      "reliability keys are documented in config.example.yaml",
      "config", "positive")
def test_defaults_are_consistent_with_example_yaml():
    assert_example_yaml_has(tuple(RELIABILITY_DEFAULTS))


@case("config.env.invalid.numeric",
      "unparseable numeric env override is tolerated, not fabricated",
      "config", "negative")
def test_invalid_numeric_env_is_tolerated(monkeypatch):
    invalid_cfg_env(monkeypatch, "DELAY_BETWEEN_REQUESTS", "banana")
    cfg = load_config()  # must not raise
    assert_cfg_no_fake_default(cfg, "delay_between_requests")
    assert cfg["delay_between_requests"] == "banana"


@case("config.env.invalid.bool",
      "unrecognised boolean env override is not treated as True",
      "config", "negative")
def test_invalid_bool_env_is_tolerated(monkeypatch):
    invalid_cfg_env(monkeypatch, "EMBED_METADATA", "maybe")
    cfg = load_config()
    assert cfg["embed_metadata"] is False


@case("config.file.missing",
      "nonexistent --config path falls back to defaults, no crash",
      "config", "negative")
def test_missing_config_file_falls_back_to_defaults(monkeypatch):
    monkeypatch.delenv("FYP2MP3_CONFIG", raising=False)
    monkeypatch.setenv("FYP2MP3_CONFIG", "/nonexistent/does_not_exist.yaml")
    cfg = load_config()  # must not raise
    assert_reliability_defaults(cfg)
    assert set(DEFAULT_CONFIG) <= set(cfg)


@case("config.defaults.immutability",
      "load_config does not mutate the shared DEFAULT_CONFIG dict",
      "config", "negative")
def test_defaults_not_mutated_by_load():
    snapshot = dict(DEFAULT_CONFIG)
    cfg = load_config()
    cfg["limit_rate"] = "999M"  # mutate the returned dict
    assert DEFAULT_CONFIG["limit_rate"] == snapshot["limit_rate"] == "1M"


@case("config.env.missing",
      "unset FYP2MP3_CONFIG still yields a full default config",
      "config", "negative")
def test_missing_config_file_env_is_tolerated(monkeypatch):
    # Isolate from any repo-local config.yaml; no config file present anywhere.
    monkeypatch.setenv("FYP2MP3_CONFIG", "/nonexistent/not_there.yaml")
    cfg = load_config()
    assert_reliability_defaults(cfg)


@case("config.auto-discover.repo-yaml",
      "a repo-local config.yaml is auto-loaded when no --config / env is set",
      "config", "positive", "regression")
def test_auto_discovers_repo_config_yaml(monkeypatch, tmp_path):
    import fyp2mp3.paths as P
    # Auto-discovery searches paths.config_candidates(): cwd first, then the
    # checkout root (see paths.source_root). Point the checkout root at a temp
    # dir holding a config.yaml and chdir to an empty dir, so the repo-local
    # file is the only candidate — the test must not depend on the developer's
    # own (gitignored) ./config.yaml being picked up from the cwd.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "config.yaml").write_text(
        "player_clients: [\"tv_downgraded\"]\nfallback_platform: [\"tv_downgraded\"]\n",
        encoding="utf-8",
    )
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    monkeypatch.setattr(P, "source_root", lambda: repo)
    monkeypatch.chdir(workdir)
    monkeypatch.delenv("FYP2MP3_CONFIG", raising=False)
    cfg = load_config()
    assert cfg["player_clients"] == ["tv_downgraded"], cfg["player_clients"]
    assert cfg["fallback_platform"] == ["tv_downgraded"], cfg["fallback_platform"]