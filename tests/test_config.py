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


def test_load_config_m3_keys_are_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.delenv("DART_API_KEY", raising=False)
    monkeypatch.setenv("EDGAR_CONTACT", "")  # `.env.example`을 그대로 복사한 경우
    config = load_config(env_file=None)
    assert config.dart_api_key is None and config.edgar_contact is None
    monkeypatch.setenv("DART_API_KEY", "dart")
    monkeypatch.setenv("EDGAR_CONTACT", "someone@example.com")
    config = load_config(env_file=None)
    assert (config.dart_api_key, config.edgar_contact) == ("dart", "someone@example.com")


def test_config_repr_hides_m3_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.setenv("DART_API_KEY", "DARTKEY-PLAIN")
    monkeypatch.setenv("EDGAR_CONTACT", "CONTACT-PLAIN")
    config = load_config(env_file=None)
    shown = f"{config!r} {config}"
    assert "DARTKEY-PLAIN" not in shown and "CONTACT-PLAIN" not in shown
    assert config.dart_api_key == "DARTKEY-PLAIN"  # 값은 그대로 읽힌다


def test_load_config_m4_keys_are_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.delenv("ECOS_API_KEY", raising=False)
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    monkeypatch.setenv("GOLDAPI_API_KEY", "")  # `.env.example`을 그대로 복사한 경우
    monkeypatch.setenv("USER_EMAIL", "   ")
    config = load_config(env_file=None)
    assert config.ecos_api_key is None and config.fred_api_key is None
    assert config.goldapi_api_key is None and config.user_email is None
    monkeypatch.setenv("ECOS_API_KEY", "ecos")
    monkeypatch.setenv("FRED_API_KEY", " fred\n")
    monkeypatch.setenv("GOLDAPI_API_KEY", "gold")
    monkeypatch.setenv("USER_EMAIL", " someone@example.com ")
    config = load_config(env_file=None)
    assert (config.ecos_api_key, config.fred_api_key) == ("ecos", "fred")
    assert (config.goldapi_api_key, config.user_email) == ("gold", "someone@example.com")


def test_config_repr_hides_m4_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    names = ("ECOS_API_KEY", "FRED_API_KEY", "GOLDAPI_API_KEY", "USER_EMAIL")
    for name in names:
        monkeypatch.setenv(name, f"{name}-PLAIN")
    config = load_config(env_file=None)
    shown = f"{config!r} {config}"
    assert not [name for name in names if f"{name}-PLAIN" in shown]
    assert config.user_email == "USER_EMAIL-PLAIN"  # 값은 그대로 읽힌다


def test_load_config_m5_keys_are_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")  # `.env.example`을 그대로 복사한 경우
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "   ")
    config = load_config(env_file=None)
    assert config.telegram_bot_token is None and config.telegram_chat_id is None
    assert config.discord_webhook_url is None
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", " 123:token\n")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-1001234")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", " https://discord.com/api/webhooks/1/abc ")
    config = load_config(env_file=None)
    assert (config.telegram_bot_token, config.telegram_chat_id) == ("123:token", "-1001234")
    assert config.discord_webhook_url == "https://discord.com/api/webhooks/1/abc"


def test_config_repr_hides_m5_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    names = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "DISCORD_WEBHOOK_URL")
    for name in names:
        monkeypatch.setenv(name, f"{name}-PLAIN")
    config = load_config(env_file=None)
    shown = f"{config!r} {config}"
    assert not [name for name in names if f"{name}-PLAIN" in shown]
    assert config.discord_webhook_url == "DISCORD_WEBHOOK_URL-PLAIN"  # 값은 그대로 읽힌다


M6_KEYS = ("NAVER_CLIENT_ID", "NAVER_CLIENT_SECRET", "FINNHUB_API_KEY", "GEMINI_API_KEY")


def test_load_config_m6_keys_are_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.delenv("NAVER_CLIENT_ID", raising=False)
    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    monkeypatch.setenv("NAVER_CLIENT_SECRET", "")  # `.env.example`을 그대로 복사한 경우
    monkeypatch.setenv("GEMINI_API_KEY", "   ")
    config = load_config(env_file=None)
    assert config.naver_client_id is None and config.naver_client_secret is None
    assert config.finnhub_api_key is None and config.gemini_api_key is None
    monkeypatch.setenv("NAVER_CLIENT_ID", " naver-id\n")
    monkeypatch.setenv("NAVER_CLIENT_SECRET", "naver-secret")
    monkeypatch.setenv("FINNHUB_API_KEY", "finnhub")
    monkeypatch.setenv("GEMINI_API_KEY", " gemini ")
    config = load_config(env_file=None)
    assert (config.naver_client_id, config.naver_client_secret) == ("naver-id", "naver-secret")
    assert (config.finnhub_api_key, config.gemini_api_key) == ("finnhub", "gemini")


def test_config_repr_hides_m6_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    for name in M6_KEYS:
        monkeypatch.setenv(name, f"{name}-PLAIN")
    config = load_config(env_file=None)
    shown = f"{config!r} {config}"
    assert not [name for name in M6_KEYS if f"{name}-PLAIN" in shown]
    assert config.gemini_api_key == "GEMINI_API_KEY-PLAIN"  # 값은 그대로 읽힌다


@pytest.mark.parametrize("value", [None, "", "   "])
def test_load_config_gemini_model_defaults(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    if value is None:
        monkeypatch.delenv("GEMINI_MODEL", raising=False)
    else:
        monkeypatch.setenv("GEMINI_MODEL", value)  # `.env.example`을 그대로 복사한 경우
    assert load_config(env_file=None).gemini_model == "gemini-helium"


@pytest.mark.parametrize("value", ["", "   "])
def test_load_config_empty_values_are_defaults(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    # `.env.example`을 그대로 복사한 경우. 빈 `LOG_LEVEL`과 `WEB_PORT`로 시작하지 못했다
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    for name in ("BASE_URL", "WEB_HOST", "WEB_PORT", "LOG_LEVEL"):
        monkeypatch.setenv(name, value)
    config = load_config(env_file=None)
    assert (config.base_url, config.web_host) == ("http://127.0.0.1:8000", "127.0.0.1")
    assert (config.web_port, config.log_level) == (8000, "INFO")


def test_load_config_log_level_is_upper_and_known(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.setenv("LOG_LEVEL", " debug\n")
    assert load_config(env_file=None).log_level == "DEBUG"
    monkeypatch.setenv("LOG_LEVEL", "VERBOSE")
    with pytest.raises(ConfigError, match=r"LOG_LEVEL\(.*로그 수준은 DEBUG, INFO"):
        load_config(env_file=None)


def test_load_config_strips_web_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.setenv("BASE_URL", " https://desk.example.com\n")
    monkeypatch.setenv("WEB_HOST", " 0.0.0.0 ")
    monkeypatch.setenv("WEB_PORT", " 9000 ")
    config = load_config(env_file=None)
    assert (config.base_url, config.web_host, config.web_port) == (
        "https://desk.example.com",
        "0.0.0.0",
        9000,
    )


def test_load_config_reads_gemini_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.setenv("GEMINI_MODEL", " gemini-3.5-flash-lite\n")
    config = load_config(env_file=None)
    assert config.gemini_model == "gemini-3.5-flash-lite"
    assert "gemini-3.5-flash-lite" in repr(config)  # 모델 이름은 비밀값이 아니다


def test_load_config_strips_spaces_around_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", "data/alpha.db")
    monkeypatch.setenv("KIWOOM_APP_KEY", "\tapp ")
    monkeypatch.setenv("KIWOOM_SECRET_KEY", "   ")  # 공백뿐이면 없는 것으로 본다
    monkeypatch.setenv("DART_API_KEY", " dart\n")
    monkeypatch.setenv("EDGAR_CONTACT", "  Tester someone@example.com ")
    config = load_config(env_file=None)
    assert (config.kiwoom_app_key, config.kiwoom_secret_key) == ("app", None)
    assert config.dart_api_key == "dart"
    assert config.edgar_contact == "Tester someone@example.com"  # 가운데 공백은 그대로다
