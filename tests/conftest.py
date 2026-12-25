from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from alpha_desk.config import Config
from alpha_desk.db import create_db_engine, create_session_factory, migrate


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(_env_file=None, db_path=tmp_path / "test.db")


@pytest.fixture
def engine(config: Config) -> Iterator[Engine]:
    """마이그레이션을 적용한 임시 DB의 엔진."""
    migrate(config)
    engine = create_db_engine(config)
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    with create_session_factory(engine)() as session:
        yield session
