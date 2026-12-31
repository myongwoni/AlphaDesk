import datetime as dt

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from alpha_desk.config import Config
from alpha_desk.domain import RunStatus
from alpha_desk.models import CollectRun, Symbol
from alpha_desk.web.app import create_app


def test_unknown_path_is_404_page(client: TestClient) -> None:
    response = client.get("/no-such-page")
    assert response.status_code == 404
    assert "없는 주소" in response.text and "/no-such-page" in response.text
    assert 'class="brand"' in response.text  # 같은 틀


def test_unhandled_error_is_500_page(app: FastAPI) -> None:
    def boom() -> None:
        raise RuntimeError("터짐")

    app.add_api_route("/boom", boom)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/boom")
    assert response.status_code == 500
    # 예외 종류만 보여 주고 본문은 로그에만 남긴다
    assert "RuntimeError" in response.text and "서버 로그를 확인하세요" in response.text
    assert "터짐" not in response.text


def test_static_files_are_served(client: TestClient) -> None:
    assert client.get("/static/app.css").status_code == 200
    script = client.get("/static/app.js").text
    assert "theme-btn" in script and "fakeBars" not in script


def test_startup_seeds_and_fixes_stale_runs(config: Config) -> None:
    first = create_app(config, run_scheduler=False)
    with first.state.session_factory() as session:
        session.add(
            CollectRun(job="cleanup", started_at=dt.datetime.now(dt.UTC), status=RunStatus.RUNNING)
        )
        session.commit()
    second = create_app(config, run_scheduler=False)
    with second.state.session_factory() as session:
        # 지수 5개, 미장 ETF 25개, 미장 후보 종목 95개. 두 번 시작해도 늘지 않는다
        assert session.scalar(select(func.count()).select_from(Symbol)) == 125
        assert session.scalars(select(CollectRun.status)).all() == [RunStatus.FAILED]
    assert "수집 실패 1건" in TestClient(second).get("/").text
