import pytest

from alpha_desk.config import ConfigError, load_config


def test_load_config_without_db_path_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DB_PATH", raising=False)
    with pytest.raises(ConfigError, match="DB_PATH"):
        load_config(env_file=None)


def test_load_config_empty_db_path_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "")
    with pytest.raises(ConfigError, match="DB_PATH"):
        load_config(env_file=None)


def test_load_config_reads_env_and_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.setenv("WEB_PORT", "9000")
    monkeypatch.delenv("BASE_URL", raising=False)
    config = load_config(env_file=None)
    assert str(config.db_path) == "data/alpha.db"
    assert config.web_port == 9000
    assert config.base_url == "http://127.0.0.1:8000"
