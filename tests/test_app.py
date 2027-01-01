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


def test_encoded_slash_in_path_is_rejected(client: TestClient) -> None:
    # 앞단의 경로 정책이 `/admin` 아래로 보지 않을 수 있는 주소다
    for path in ("/admin%2Fcollect", "/admin%2fcollect", "/admin%5Ccollect", "/static%2fapp.css"):
        response = client.get(path)
        assert response.status_code == 400, path
        assert "인코딩된 구분자" in response.text and 'class="brand"' in response.text
    assert client.post("/admin%2Fcollect/backup/run").status_code == 400


def test_encoded_slash_outside_path_is_allowed(client: TestClient) -> None:
    assert client.get("/admin/collect").status_code == 200
    assert client.get("/admin/collect?q=a%2Fb").status_code == 200  # 쿼리는 보지 않는다
    assert client.get("/static/app.css?v=a%2Fb").status_code == 200
    assert client.get("/no%20such").status_code == 404  # 다른 인코딩은 그대로 라우팅한다


def test_api_doc_paths_are_off(client: TestClient) -> None:
    # 관리 경로의 목록이 사이트 정책만 통과한 사람에게 보이지 않게 한다
    for path in ("/openapi.json", "/docs", "/redoc"):
        assert client.get(path).status_code == 404, path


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
