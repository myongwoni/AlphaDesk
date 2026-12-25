"""Alembic 실행 환경. DB 주소는 `alpha_desk.config`에서 읽는다."""

from alembic import context

from alpha_desk.config import Config, load_config
from alpha_desk.db import create_db_engine
from alpha_desk.models import Base

target_metadata = Base.metadata


def run_migrations() -> None:
    # 코드에서 부르면 migrate()가 넘긴 설정을, 명령줄에서 부르면 `.env`를 쓴다
    config: Config = context.config.attributes.get("config") or load_config()
    engine = create_db_engine(config)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=target_metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("오프라인(SQL 출력) 방식은 지원하지 않습니다. DB에 직접 적용하세요.")
run_migrations()
