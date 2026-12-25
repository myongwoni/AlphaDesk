import datetime as dt
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from alpha_desk.config import Config
from alpha_desk.db import create_db_engine, create_session_factory, migrate
from alpha_desk.domain import RunStatus
from alpha_desk.models import CollectRun
from alpha_desk.web.app import create_app

RUN_STARTED = dt.datetime(2026, 12, 24, 9, 4, tzinfo=dt.UTC)  # 한국시간 18:04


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


@pytest.fixture
def app(config: Config) -> FastAPI:
    """스케줄러를 끈 앱."""
    return create_app(config, run_scheduler=False)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, follow_redirects=False) as client:
        yield client


@pytest.fixture
def add_run(app: FastAPI) -> Callable[..., None]:
    """`cleanup` 작업의 수집 이력 한 건을 넣는다. 끝난 실행은 3분 12초가 걸린 것으로 둔다."""

    def _add_run(status: RunStatus, **values: object) -> None:
        finished = None if status == RunStatus.RUNNING else RUN_STARTED + dt.timedelta(seconds=192)
        with app.state.session_factory() as session:
            session.add(
                CollectRun(
                    job="cleanup",
                    started_at=RUN_STARTED,
                    finished_at=finished,
                    status=status,
                    **values,
                )
            )
            session.commit()

    return _add_run
