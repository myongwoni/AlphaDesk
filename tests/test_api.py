import datetime as dt
from collections.abc import Callable

from fastapi import FastAPI
from fastapi.testclient import TestClient

from alpha_desk.domain import Market, RunStatus, SectorGroupKind, SymbolKind
from alpha_desk.models import InvestorFlowDaily, PriceDaily, SectorGroup, SectorReturn, Symbol

DAY = dt.date(2026, 12, 24)


def _never_run(*jobs: str) -> list[dict[str, object]]:
    return [
        {"job": job, "status": None, "started_at": None, "finished_at": None, "row_count": None}
        for job in jobs
    ]


# 실행한 적이 없는 수집 작업. 작업 표의 순서대로 `cleanup` 앞에 나온다
NEVER_RUN = _never_run(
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
# `cleanup` 뒤의 작업: 일정 있는 백업과 일정 없는 작업(주도 섹터 재계산). 수집 상태 화면의
# 갱신이 이 응답을 쓴다
AFTER_CLEANUP = _never_run("backup", "rejudge_kr", "rejudge_us")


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
            *AFTER_CLEANUP,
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
            *AFTER_CLEANUP,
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


def _add_group(app: FastAPI, returns: dict[dt.date, dict[int, float]]) -> int:
    """섹터 그룹 하나와 날짜별 기간 수익률을 넣고 그룹 id를 돌려준다."""
    with app.state.session_factory() as session:
        group = SectorGroup(market=Market.KR, kind=SectorGroupKind.THEME, name="조선")
        session.add(group)
        session.flush()
        for date, values in returns.items():
            for days, value in values.items():
                session.add(SectorReturn(group_id=group.id, date=date, days=days, return_pct=value))
        session.commit()
        return group.id


def test_sector_returns_json_has_periods_and_ascending_points(
    app: FastAPI, client: TestClient
) -> None:
    group_id = _add_group(
        app,
        {
            DAY: {20: 1.2, 60: 3.4},
            # 60일 값이 없는 날은 그 점에서 키를 뺀다
            DAY - dt.timedelta(days=1): {20: -0.5},
            # 판정 기간이 아닌 값만 있는 날은 싣지 않는다
            DAY - dt.timedelta(days=2): {120: 9.9},
        },
    )
    assert client.get(f"/api/sectors/{group_id}/returns").json() == {
        "periods": [20, 60],
        "points": [
            {"time": "2026-12-23", "20": -0.5},
            {"time": "2026-12-24", "20": 1.2, "60": 3.4},
        ],
    }


def test_sector_returns_json_without_rows_is_empty(app: FastAPI, client: TestClient) -> None:
    group_id = _add_group(app, {})
    assert client.get(f"/api/sectors/{group_id}/returns").json() == {
        "periods": [20, 60],
        "points": [],
    }


def test_sector_returns_json_unknown_id_is_404_json(client: TestClient) -> None:
    response = client.get("/api/sectors/99999/returns")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert "99999" in response.json()["detail"]
