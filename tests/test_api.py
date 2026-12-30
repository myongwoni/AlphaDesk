import datetime as dt
from collections.abc import Callable

from fastapi import FastAPI
from fastapi.testclient import TestClient

from alpha_desk.domain import Market, RunStatus, SymbolKind
from alpha_desk.models import InvestorFlowDaily, PriceDaily, Symbol

DAY = dt.date(2026, 12, 24)

# 실행한 적이 없는 수집 작업. 작업 표의 순서대로 `cleanup` 앞에 나온다
NEVER_RUN = [
    {"job": job, "status": None, "started_at": None, "finished_at": None, "row_count": None}
    for job in (
        "collect_kr",
        "collect_us",
        "disclosures_kr",
        "disclosures_us",
        "financials",
        "macro",
        "events",
        "news",
        "briefing_kr",
        "briefing_us",
    )
]


def test_status_json_before_any_run(client: TestClient) -> None:
    assert client.get("/api/collect/status").json() == {
        "running": [],
        "jobs": [
            *NEVER_RUN,
            {
                "job": "cleanup",
                "status": None,
                "started_at": None,
                "finished_at": None,
                "row_count": None,
            },
        ],
    }


def test_status_json_shows_last_run_and_running(
    app: FastAPI, client: TestClient, add_run: Callable[..., None]
) -> None:
    add_run(RunStatus.SUCCESS, row_count=1)
    add_run(RunStatus.FAILED, row_count=2)
    lock = app.state.scheduler._locks["cleanup"]
    assert lock.acquire(blocking=False)
    try:
        body = client.get("/api/collect/status").json()
    finally:
        lock.release()
    assert body == {
        "running": ["cleanup"],
        "jobs": [
            *NEVER_RUN,
            {
                "job": "cleanup",
                "status": "failed",
                "started_at": "2026-12-24T09:04:00+00:00",
                "finished_at": "2026-12-24T09:07:12+00:00",
                "row_count": 2,
            },
        ],
    }


def _add_symbol(app: FastAPI) -> int:
    with app.state.session_factory() as session:
        symbol = Symbol(
            market=Market.KR, code="000010", name="예시조선", kind=SymbolKind.STOCK, currency="KRW"
        )
        session.add(symbol)
        session.commit()
        return symbol.id


def test_bars_json_is_ascending_with_all_rows(app: FastAPI, client: TestClient) -> None:
    symbol_id = _add_symbol(app)
    with app.state.session_factory() as session:
        # 최신 날짜부터 넣어도 오름차순으로 나온다
        for offset in range(3):
            session.add(
                PriceDaily(
                    symbol_id=symbol_id,
                    date=DAY - dt.timedelta(days=offset),
                    open=100.0 + offset,
                    high=110.5,
                    low=90.0,
                    close=105.0,
                    volume=1000 * (offset + 1),
                    trade_value=5,
                )
            )
        session.commit()
    body = client.get(f"/api/symbols/{symbol_id}/bars").json()
    assert [bar["time"] for bar in body] == ["2026-12-22", "2026-12-23", "2026-12-24"]
    assert body[-1] == {
        "time": "2026-12-24",
        "open": 100.0,
        "high": 110.5,
        "low": 90.0,
        "close": 105.0,
        "volume": 1000,
    }


def test_flows_json_is_ascending_latest_60(app: FastAPI, client: TestClient) -> None:
    symbol_id = _add_symbol(app)
    with app.state.session_factory() as session:
        for offset in range(61):
            session.add(
                InvestorFlowDaily(
                    symbol_id=symbol_id,
                    date=DAY - dt.timedelta(days=offset),
                    foreign_net=offset,
                    institution_net=-offset,
                    individual_net=7,
                )
            )
        session.commit()
    body = client.get(f"/api/symbols/{symbol_id}/flows").json()
    assert len(body) == 60  # 가장 오래된 하루는 빠진다
    assert body[0]["time"] == "2026-10-26" and body[-1]["time"] == "2026-12-24"
    assert body[0] == {
        "time": "2026-10-26",
        "foreign_net": 59,
        "institution_net": -59,
        "individual_net": 7,
    }


def test_symbol_json_without_rows_is_empty_list(app: FastAPI, client: TestClient) -> None:
    symbol_id = _add_symbol(app)
    assert client.get(f"/api/symbols/{symbol_id}/bars").json() == []
    assert client.get(f"/api/symbols/{symbol_id}/flows").json() == []


def test_symbol_json_unknown_id_is_404_json(client: TestClient) -> None:
    for kind in ("bars", "flows"):
        response = client.get(f"/api/symbols/9999/{kind}")
        assert response.status_code == 404
        assert response.headers["content-type"].startswith("application/json")
        assert "9999" in response.json()["detail"]
