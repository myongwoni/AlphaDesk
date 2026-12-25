from fastapi import FastAPI
from fastapi.testclient import TestClient

from alpha_desk.config import Config
from alpha_desk.domain import Market, SymbolKind
from alpha_desk.models import Symbol
from alpha_desk.web.app import create_app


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
