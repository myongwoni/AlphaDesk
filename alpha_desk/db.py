"""DB 연결과 구조 갱신."""

from pathlib import Path
from sqlite3 import Connection as SqliteConnection

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from alpha_desk.config import Config

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def create_db_engine(config: Config) -> Engine:
    """SQLite 엔진을 만든다. `DB_PATH`의 상위 폴더가 없으면 만든다."""
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{config.db_path}")

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection: SqliteConnection, _record: object) -> None:
        # foreign_keys와 busy_timeout은 연결마다 꺼진 채로 시작하므로 매번 건다
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine)


def migrate(config: Config) -> None:
    """Alembic으로 DB 구조를 최신으로 올린다. 이미 최신이면 아무것도 하지 않는다."""
    alembic_config = AlembicConfig(_PROJECT_ROOT / "alembic.ini")
    # 실행한 폴더와 관계없이 찾도록 절대 경로로 바꾼다
    alembic_config.set_main_option("script_location", str(_PROJECT_ROOT / "migrations"))
    alembic_config.attributes["config"] = config
    command.upgrade(alembic_config, "head")
