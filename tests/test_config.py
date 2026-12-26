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


def test_load_config_kiwoom_keys_are_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.delenv("KIWOOM_APP_KEY", raising=False)
    monkeypatch.setenv("KIWOOM_SECRET_KEY", "")  # `.env.example`을 그대로 복사한 경우
    config = load_config(env_file=None)
    assert config.kiwoom_app_key is None and config.kiwoom_secret_key is None
    monkeypatch.setenv("KIWOOM_APP_KEY", "app")
    monkeypatch.setenv("KIWOOM_SECRET_KEY", "secret")
    config = load_config(env_file=None)
    assert (config.kiwoom_app_key, config.kiwoom_secret_key) == ("app", "secret")


def test_config_repr_hides_kiwoom_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.setenv("KIWOOM_APP_KEY", "APPKEY-PLAIN")
    monkeypatch.setenv("KIWOOM_SECRET_KEY", "SECRETKEY-PLAIN")
    config = load_config(env_file=None)
    shown = f"{config!r} {config}"
    assert "APPKEY-PLAIN" not in shown and "SECRETKEY-PLAIN" not in shown
    assert config.kiwoom_app_key == "APPKEY-PLAIN"  # 값은 그대로 읽힌다
