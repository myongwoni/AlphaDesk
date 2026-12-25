from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

from alpha_desk.config import Config
from alpha_desk.db import create_db_engine, migrate


def test_engine_sets_pragmas(session: Session) -> None:
    assert session.execute(text("PRAGMA journal_mode")).scalar() == "wal"
    assert session.execute(text("PRAGMA foreign_keys")).scalar() == 1
    assert session.execute(text("PRAGMA busy_timeout")).scalar() == 5000


def test_engine_creates_missing_parent_dir(tmp_path: Path) -> None:
    config = Config(_env_file=None, db_path=tmp_path / "nested" / "dir" / "test.db")
    engine = create_db_engine(config)
    with engine.connect():
        pass
    engine.dispose()
    assert config.db_path.exists()


def test_migrate_twice_is_ok(config: Config) -> None:
    migrate(config)
    migrate(config)
    assert config.db_path.exists()
