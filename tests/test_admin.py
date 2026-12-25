from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from alpha_desk.domain import ErrorKind, RunStatus
from alpha_desk.models import CollectRun, Symbol

ORIGIN = {"Origin": "http://127.0.0.1:8000"}


def _register(client: TestClient, market: str, code: str, name: str) -> object:
    data = {"market": market, "code": code, "name": name}
    return client.post("/admin/watchlist", data=data, headers=ORIGIN)


def _symbol(app: FastAPI, code: str) -> Symbol:
    with app.state.session_factory() as session:
        return session.scalars(select(Symbol).where(Symbol.code == code)).one()


def test_admin_redirects_to_watchlist(client: TestClient) -> None:
    response = client.get("/admin")
    assert (response.status_code, response.headers["location"]) == (303, "/admin/watchlist")


def test_register_shows_in_list_and_dashboard(app: FastAPI, client: TestClient) -> None:
    response = _register(client, "KR", " 005930 ", " 삼성전자 ")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/admin/watchlist?notice=")
    page = client.get(response.headers["location"]).text
    assert "등록했습니다: 삼성전자 (005930)" in page and "대기" in page and "끄기" in page
    assert "삼성전자" in client.get("/").text
    symbol = _symbol(app, "005930")
    assert (symbol.name, symbol.kind, symbol.currency) == ("삼성전자", "stock", "KRW")
    assert (symbol.is_watch, symbol.is_active) == (True, True)


def test_register_us_code_is_uppercased(app: FastAPI, client: TestClient) -> None:
    assert _register(client, "US", "brk.b", "Berkshire").status_code == 303
    assert _symbol(app, "BRK.B").currency == "USD"
    assert "Berkshire" in client.get("/?market=US").text


@pytest.mark.parametrize(
    ("market", "code", "name", "expected"),
    [
        ("KR", "12345", "이름", "국장 코드는 영숫자 6자리"),
        ("KR", "12345!", "이름", "국장 코드는 영숫자 6자리"),
        ("US", "TOOLONGCODE1", "이름", "미장 코드는"),
        ("US", "", "이름", "미장 코드는"),
        ("KR", "005930", " ", "이름은 1~50자"),
        ("KR", "005930", "가" * 51, "이름은 1~50자"),
        ("JP", "005930", "이름", "시장을 고르세요"),
    ],
)
def test_register_invalid_input_is_400(
    app: FastAPI, client: TestClient, market: str, code: str, name: str, expected: str
) -> None:
    response = _register(client, market, code, name)
    assert response.status_code == 400
    assert expected in response.text
    with app.state.session_factory() as session:
        assert session.scalars(select(Symbol).where(Symbol.is_watch)).all() == []


def test_register_duplicate_watch_symbol_is_not_saved(app: FastAPI, client: TestClient) -> None:
    _register(client, "KR", "005930", "삼성전자")
    response = _register(client, "KR", "005930", "다른이름")
    assert response.status_code == 303
    assert "이미 등록된 종목" in client.get(response.headers["location"]).text
    assert _symbol(app, "005930").name == "삼성전자"


def test_register_existing_non_watch_symbol_only_turns_watch_on(
    app: FastAPI, client: TestClient
) -> None:
    with app.state.session_factory() as session:
        session.add(Symbol(market="KR", code="005930", name="원래이름", kind="etf", currency="KRW"))
        session.commit()
    assert _register(client, "KR", "005930", "새이름").status_code == 303
    symbol = _symbol(app, "005930")
    assert (symbol.is_watch, symbol.name, symbol.kind) == (True, "원래이름", "etf")


def test_toggle_turns_off_and_on(app: FastAPI, client: TestClient) -> None:
    _register(client, "KR", "005930", "삼성전자")
    symbol_id = _symbol(app, "005930").id
    response = client.post(f"/admin/watchlist/{symbol_id}/toggle", headers=ORIGIN)
    assert response.status_code == 303
    assert _symbol(app, "005930").is_active is False
    assert "삼성전자" not in client.get("/").text
    page = client.get(response.headers["location"]).text
    assert "껐습니다" in page and "켜기" in page and "삼성전자" in page  # 목록에는 남는다
    client.post(f"/admin/watchlist/{symbol_id}/toggle", headers=ORIGIN)
    assert _symbol(app, "005930").is_active is True
    assert "삼성전자" in client.get("/").text


def test_toggle_unknown_or_non_watch_symbol_is_404(app: FastAPI, client: TestClient) -> None:
    assert client.post("/admin/watchlist/9999/toggle", headers=ORIGIN).status_code == 404
    kospi_id = _symbol(app, "KOSPI").id
    assert client.post(f"/admin/watchlist/{kospi_id}/toggle", headers=ORIGIN).status_code == 404
    assert client.post("/admin/watchlist/abc/toggle", headers=ORIGIN).status_code == 400


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://evil.example"}])
def test_post_without_matching_origin_is_403(
    app: FastAPI, client: TestClient, headers: dict[str, str]
) -> None:
    data = {"market": "KR", "code": "005930", "name": "삼성전자"}
    assert client.post("/admin/watchlist", data=data, headers=headers).status_code == 403
    assert client.post("/admin/watchlist/1/toggle", headers=headers).status_code == 403
    with app.state.session_factory() as session:
        assert session.scalars(select(Symbol).where(Symbol.is_watch)).all() == []


def _run_count(app: FastAPI) -> int:
    with app.state.session_factory() as session:
        return session.scalar(select(func.count()).select_from(CollectRun))


def test_collect_page_without_runs_shows_guide(client: TestClient) -> None:
    page = client.get("/admin/collect").text
    assert "수집 이력 정리" in page and "매일 04:00" in page and "지금 실행" in page
    assert "수집 이력이 없습니다" in page


def test_collect_page_shows_history(
    app: FastAPI, client: TestClient, add_run: Callable[..., None]
) -> None:
    add_run(RunStatus.SUCCESS, row_count=7)
    page = client.get("/admin/collect").text
    assert "12-24 18:04" in page  # 한국시간
    assert "성공" in page and "3분 12초" in page


def test_collect_page_failed_only(
    app: FastAPI, client: TestClient, add_run: Callable[..., None]
) -> None:
    add_run(RunStatus.SUCCESS, row_count=7)
    add_run(RunStatus.FAILED, error_kind=ErrorKind.TEMPORARY, error_message="응답 시간 초과")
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
