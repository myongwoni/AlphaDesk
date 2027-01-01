"""환경 설정: `.env`와 환경변수에서 읽는다."""

from pathlib import Path

from pydantic import Field, ValidationError, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

GEMINI_MODEL_DEFAULT = "gemini-helium"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class ConfigError(Exception):
    """환경 설정이 없거나 잘못되어 시작할 수 없다."""


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    db_path: Path
    base_url: str = "http://127.0.0.1:8000"
    web_host: str = "127.0.0.1"
    web_port: int = 8000
    log_level: str = "INFO"
    # DB 백업을 둘 폴더. 비어 있으면 백업하지 않는다
    backup_dir: Path | None = None
    # 어댑터 키는 없어도 시작한다. 그 어댑터는 "미설정"으로 두고 건너뛴다
    # `repr`에 키가 평문으로 나오지 않게 뺀다
    kiwoom_app_key: str | None = Field(default=None, repr=False)
    kiwoom_secret_key: str | None = Field(default=None, repr=False)
    dart_api_key: str | None = Field(default=None, repr=False)
    edgar_contact: str | None = Field(default=None, repr=False)  # SEC 요청에 표기할 연락처
    ecos_api_key: str | None = Field(default=None, repr=False)
    fred_api_key: str | None = Field(default=None, repr=False)
    goldapi_api_key: str | None = Field(default=None, repr=False)
    user_email: str | None = Field(default=None, repr=False)  # BLS 요청에 표기할 연락처
    # 알림 채널. 텔레그램은 토큰과 채팅 ID가 둘 다 있어야 설정된 것이다. 웹훅은 주소가 곧 비밀값이다
    telegram_bot_token: str | None = Field(default=None, repr=False)
    telegram_chat_id: str | None = Field(default=None, repr=False)
    discord_webhook_url: str | None = Field(default=None, repr=False)
    # 뉴스와 실적 발표일. 네이버는 ID와 시크릿이 둘 다 있어야 설정된 것이다
    naver_client_id: str | None = Field(default=None, repr=False)
    naver_client_secret: str | None = Field(default=None, repr=False)
    finnhub_api_key: str | None = Field(default=None, repr=False)
    # AI 문장. 모델 이름은 비밀값이 아니다
    gemini_api_key: str | None = Field(default=None, repr=False)
    gemini_model: str = GEMINI_MODEL_DEFAULT

    @field_validator("db_path", mode="before")
    @classmethod
    def _reject_empty_db_path(cls, value: object) -> object:
        # `.env.example`을 그대로 복사하면 빈 문자열이 오는데, 그대로 두면 현재 폴더로 해석된다
        if isinstance(value, str) and not value.strip():
            raise ValueError("값이 비어 있습니다")
        return value

    @field_validator(
        "backup_dir",
        "kiwoom_app_key",
        "kiwoom_secret_key",
        "dart_api_key",
        "edgar_contact",
        "ecos_api_key",
        "fred_api_key",
        "goldapi_api_key",
        "user_email",
        "telegram_bot_token",
        "telegram_chat_id",
        "discord_webhook_url",
        "naver_client_id",
        "naver_client_secret",
        "finnhub_api_key",
        "gemini_api_key",
        mode="before",
    )
    @classmethod
    def _empty_key_is_unset(cls, value: object) -> object:
        # `.env.example`의 빈 값은 키(백업 폴더)가 없는 것으로 본다. 붙여 넣다 섞인 앞뒤 공백은 뗀다
        return (value.strip() or None) if isinstance(value, str) else value

    @field_validator("base_url", "web_host", "web_port", "log_level", "gemini_model", mode="before")
    @classmethod
    def _empty_is_default(cls, value: object, info: ValidationInfo) -> object:
        # `.env.example`을 그대로 복사해 값이 비었으면 그 항목의 기본값을 쓴다
        if not isinstance(value, str):
            return value
        return value.strip() or cls.model_fields[info.field_name].default

    @field_validator("log_level")
    @classmethod
    def _known_log_level(cls, value: str) -> str:
        # 모르는 이름은 `logging.basicConfig`에서 죽으므로 여기서 안내와 함께 거절한다
        level = value.upper()
        if level not in LOG_LEVELS:
            raise ValueError(f"로그 수준은 {', '.join(LOG_LEVELS)} 중 하나여야 합니다")
        return level


def load_config(env_file: str | None = ".env") -> Config:
    """설정을 읽는다. 값이 없거나 틀리면 항목 이름과 원인을 담아 `ConfigError`를 던진다."""
    try:
        return Config(_env_file=env_file)
    except ValidationError as exc:
        problems = ", ".join(
            f"{'.'.join(str(part) for part in error['loc']).upper()}({error['msg']})"
            for error in exc.errors()
        )
        raise ConfigError(
            f"환경 설정 오류: {problems}. `.env` 또는 환경변수를 확인하세요."
        ) from exc
