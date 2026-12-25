import datetime as dt
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from alpha_desk.config import Config
from alpha_desk.domain import ErrorKind, RunStatus
from alpha_desk.models import CollectRun
from alpha_desk.web.app import create_app

ORIGIN = {"Origin": "http://127.0.0.1:8000"}
STARTED = dt.datetime(2026, 12, 24, 9, 4, tzinfo=dt.UTC)  # 한국시간 18:04


@pytest.fixture
def app(config: Config) -> FastAPI:
    return create_app(config, run_scheduler=False)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, follow_redirects=False) as client:
        yield client


def _add_run(app: FastAPI, status: RunStatus, **values: object) -> None:
    finished = None if status == RunStatus.RUNNING else STARTED + dt.timedelta(seconds=192)
    with app.state.session_factory() as session:
        session.add(
            CollectRun(
                job="cleanup", started_at=STARTED, finished_at=finished, status=status, **values
            )
        )
        session.commit()


def _run_count(app: FastAPI) -> int:
    with app.state.session_factory() as session:
        return session.scalar(select(func.count()).select_from(CollectRun))


def test_collect_page_without_runs_shows_guide(client: TestClient) -> None:
    page = client.get("/admin/collect").text
    assert "수집 이력 정리" in page and "매일 04:00" in page and "지금 실행" in page
    assert "수집 이력이 없습니다" in page


def test_collect_page_shows_history(app: FastAPI, client: TestClient) -> None:
    _add_run(app, RunStatus.SUCCESS, row_count=7)
    page = client.get("/admin/collect").text
    assert "12-24 18:04" in page  # 한국시간
    assert "성공" in page and "3분 12초" in page


def test_collect_page_failed_only(app: FastAPI, client: TestClient) -> None:
    _add_run(app, RunStatus.SUCCESS, row_count=7)
    _add_run(app, RunStatus.FAILED, error_kind=ErrorKind.TEMPORARY, error_message="응답 시간 초과")
    everything = client.get("/admin/collect").text
    assert "응답 시간 초과" in everything and "temporary" in everything
    assert everything.count("3분 12초") == 2
    failed = client.get("/admin/collect?failed=1").text
    assert "응답 시간 초과" in failed and failed.count("3분 12초") == 1
    assert "수집 실패 1건" in failed  # 메뉴의 수집 상태 표시


def test_run_now_adds_history(app: FastAPI, client: TestClient) -> None:
    response = client.post("/admin/collect/cleanup/run", headers=ORIGIN)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/admin/collect?notice=")
    assert _run_count(app) == 1
    page = client.get(response.headers["location"]).text
    assert "실행을 요청했습니다" in page and "성공" in page


def test_run_now_while_running_does_not_run(app: FastAPI, client: TestClient) -> None:
    lock = app.state.scheduler._locks["cleanup"]
    assert lock.acquire(blocking=False)
    try:
        response = client.post("/admin/collect/cleanup/run", headers=ORIGIN)
        assert response.status_code == 303
        page = client.get(response.headers["location"]).text
        assert "이미 실행 중입니다" in page and "disabled" in page
        assert _run_count(app) == 0
    finally:
        lock.release()


def test_run_now_unknown_job_is_404(app: FastAPI, client: TestClient) -> None:
    assert client.post("/admin/collect/nope/run", headers=ORIGIN).status_code == 404
    assert _run_count(app) == 0


def test_run_now_without_origin_is_403(app: FastAPI, client: TestClient) -> None:
    assert client.post("/admin/collect/cleanup/run").status_code == 403
    assert _run_count(app) == 0


def test_status_json_before_any_run(client: TestClient) -> None:
    assert client.get("/api/collect/status").json() == {
        "running": [],
        "jobs": [
            {
                "job": "cleanup",
                "status": None,
                "started_at": None,
                "finished_at": None,
                "row_count": None,
            }
        ],
    }


def test_status_json_shows_last_run_and_running(app: FastAPI, client: TestClient) -> None:
    _add_run(app, RunStatus.SUCCESS, row_count=1)
    _add_run(app, RunStatus.FAILED, row_count=2)
    lock = app.state.scheduler._locks["cleanup"]
    assert lock.acquire(blocking=False)
    try:
        body = client.get("/api/collect/status").json()
    finally:
        lock.release()
    assert body == {
        "running": ["cleanup"],
        "jobs": [
            {
                "job": "cleanup",
                "status": "failed",
                "started_at": "2026-12-24T09:04:00+00:00",
                "finished_at": "2026-12-24T09:07:12+00:00",
                "row_count": 2,
            }
        ],
    }
