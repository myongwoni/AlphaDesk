"""환경 설정: `.env`와 환경변수에서 읽는다."""

from pathlib import Path

from pydantic import ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigError(Exception):
    """환경 설정이 없거나 잘못되어 시작할 수 없다."""


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    db_path: Path
    base_url: str = "http://127.0.0.1:8000"
    web_host: str = "127.0.0.1"
    web_port: int = 8000
    log_level: str = "INFO"

    @field_validator("db_path", mode="before")
    @classmethod
    def _reject_empty_db_path(cls, value: object) -> object:
        # `.env.example`을 그대로 복사하면 빈 문자열이 오는데, 그대로 두면 현재 폴더로 해석된다
        if isinstance(value, str) and not value.strip():
            raise ValueError("값이 비어 있습니다")
        return value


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
