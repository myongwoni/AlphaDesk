import datetime as dt
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from alpha_desk.config import Config
from alpha_desk.domain import Market, RunStatus, SymbolKind
from alpha_desk.models import CollectRun, Symbol
from alpha_desk.web.app import create_app


@pytest.fixture
def app(config: Config) -> FastAPI:
    return create_app(config, run_scheduler=False)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as client:
        yield client


def _add_symbol(app: FastAPI, market: Market, code: str, name: str, **flags: bool) -> None:
    values = {"is_watch": True, "is_active": True, **flags}
    with app.state.session_factory() as session:
        session.add(
            Symbol(
                market=market, code=code, name=name, kind=SymbolKind.STOCK, currency="KRW", **values
            )
        )
        session.commit()


def test_dashboard_empty_shows_guide(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "관심종목이 없습니다" in response.text
    assert "/admin/watchlist" in response.text
    assert "수집 정상" in response.text
    assert "KOSPI" not in response.text  # 지수는 관심종목이 아니다


def test_dashboard_shows_active_watch_symbols_of_market(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "005930", "삼성전자")
    _add_symbol(app, Market.KR, "000660", "꺼진종목", is_active=False)
    _add_symbol(app, Market.KR, "035420", "관심아님", is_watch=False)
    _add_symbol(app, Market.US, "AAPL", "Apple")
    kr = client.get("/").text
    assert "삼성전자" in kr and "005930" in kr and "외국인" in kr
    assert "꺼진종목" not in kr and "관심아님" not in kr and "Apple" not in kr
    us = client.get("/?market=US").text
    assert "Apple" in us and "AAPL" in us
    assert "삼성전자" not in us and "외국인" not in us


def test_dashboard_unknown_market_is_400(client: TestClient) -> None:
    response = client.get("/?market=JP")
    assert response.status_code == 400
    assert "알 수 없는 시장" in response.text


def test_health_ok(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_without_expected_scheduler_is_503(config: Config) -> None:
    # 수명 주기를 시작하지 않아 스케줄러가 꺼져 있는 앱
    response = TestClient(create_app(config, run_scheduler=True)).get("/health")
    assert response.status_code == 503
    assert "스케줄러" in response.json()["detail"]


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
    assert "RuntimeError: 터짐" in response.text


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
        assert session.scalar(select(func.count()).select_from(Symbol)) == 5
        assert session.scalars(select(CollectRun.status)).all() == [RunStatus.FAILED]
    assert "수집 실패 1건" in TestClient(second).get("/").text
