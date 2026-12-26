import datetime as dt
from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from alpha_desk import queries, routing
from alpha_desk.adapters.kiwoom import KiwoomAdapter
from alpha_desk.adapters.yahoo import YahooAdapter
from alpha_desk.config import Config
from alpha_desk.domain import AuthError, ErrorKind, RunStatus
from alpha_desk.models import CollectRun, PriceDaily, Symbol
from alpha_desk.web.app import create_app

ORIGIN = {"Origin": "http://127.0.0.1:8000"}


class FakeAdapter:
    """점검 횟수를 세고, 정해 둔 오류를 내는 가짜 어댑터."""

    def __init__(self, name: str, available: bool = True) -> None:
        self.name = name
        self.error: Exception | None = None
        self.checked = 0
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        self.checked += 1
        if self.error is not None:
            raise self.error


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeAdapter]:
    """실제 어댑터 대신 가짜를 등록한다. 앱을 만들기 전에 바꿔야 하므로 항상 먼저 실행한다.

    이름이 연결 설정에 없어서 종목을 등록할 때 실행되는 수집 작업은 아무것도 받지 않는다.
    """
    adapters = [FakeAdapter("fake_on"), FakeAdapter("fake_off", available=False)]
    factories = [lambda _config, adapter=adapter: adapter for adapter in adapters]
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", factories)
    return {adapter.name: adapter for adapter in adapters}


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


@pytest.mark.parametrize(("market", "code"), [("KR", "KOSDAQ"), ("US", "SPX")])
def test_register_index_is_400(app: FastAPI, client: TestClient, market: str, code: str) -> None:
    response = _register(client, market, code, "지수")
    assert response.status_code == 400
    assert "지수는 관심종목으로 등록할 수 없습니다" in response.text
    assert f'value="{code}"' in response.text  # 넣은 값은 남는다
    assert _symbol(app, code).is_watch is False
    assert _run_count(app) == 0  # 수집 작업도 요청하지 않는다


def test_toggle_index_is_404_even_if_watch_flag_is_on(app: FastAPI, client: TestClient) -> None:
    with app.state.session_factory() as session:
        kospi = session.scalars(select(Symbol).where(Symbol.code == "KOSPI")).one()
        kospi.is_watch = True
        session.commit()
        kospi_id = kospi.id
    assert client.post(f"/admin/watchlist/{kospi_id}/toggle", headers=ORIGIN).status_code == 404
    assert _symbol(app, "KOSPI").is_active is True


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


def test_register_requests_market_collect_job(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested: list[str] = []
    monkeypatch.setattr(app.state.scheduler, "run_now", requested.append)
    _register(client, "KR", "005930", "삼성전자")
    _register(client, "US", "AAPL", "Apple")
    _register(client, "KR", "005930", "삼성전자")  # 이미 등록된 종목은 실행하지 않는다
    _register(client, "KR", "bad", "이름")  # 저장하지 않은 요청도 실행하지 않는다
    assert requested == ["collect_kr", "collect_us"]


def test_register_while_collect_running_does_not_request(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested: list[str] = []
    monkeypatch.setattr(app.state.scheduler, "run_now", requested.append)
    monkeypatch.setattr(app.state.scheduler, "running_jobs", lambda: ["collect_kr"])
    response = _register(client, "KR", "005930", "삼성전자")
    assert response.status_code == 303 and requested == []
    assert "적재 중" in client.get("/admin/watchlist").text


def _add_collect_run(app: FastAPI, job: str, status: RunStatus, **values: object) -> None:
    started = dt.datetime(2026, 12, 24, 9, 0, tzinfo=dt.UTC)
    with app.state.session_factory() as session:
        session.add(
            CollectRun(job=job, started_at=started, finished_at=started, status=status, **values)
        )
        session.commit()


def test_watchlist_shows_four_load_states(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    for code in ("000010", "000020", "000030"):
        _register(client, "KR", code, f"국내{code}")
    _register(client, "US", "AAPL", "Apple")
    with app.state.session_factory() as session:
        done = session.scalars(select(Symbol).where(Symbol.code == "000010")).one()
        done.price_source = "kiwoom"
        for day in (22, 23):
            bar = {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1}
            session.add(PriceDaily(symbol_id=done.id, date=dt.date(2026, 12, day), **bar))
        session.commit()
    # 일봉이 있는 종목은 실패 대상에 있어도 완료다. 지난 실행의 실패는 보지 않는다
    _add_collect_run(app, "collect_kr", RunStatus.FAILED, error_message="실패한 대상: KR:000030")
    _add_collect_run(
        app, "collect_kr", RunStatus.FAILED, error_message="실패한 대상: KR:000010, KR:000020"
    )
    monkeypatch.setattr(app.state.scheduler, "running_jobs", lambda: ["collect_us"])

    with app.state.session_factory() as session:
        symbols = queries.watch_symbols(session)
        states = queries.load_states(session, symbols, ["collect_us"])
        by_code = {symbol.code: states[symbol.id] for symbol in symbols}
    assert {code: str(state.status) for code, state in by_code.items()} == {
        "000010": "done",
        "000020": "failed",
        "000030": "waiting",
        "AAPL": "loading",
    }
    assert by_code["000010"].last_date == dt.date(2026, 12, 23)

    page = client.get("/admin/watchlist").text
    assert "완료" in page and "~ 2026-12-23" in page and "kiwoom" in page
    assert "적재 중" in page and "badge fail" in page and "대기" in page


def test_failed_targets_reads_only_failed_target_message() -> None:
    def run(status: RunStatus, message: str | None) -> CollectRun:
        return CollectRun(job="collect_kr", status=status, error_message=message)

    targets = queries.failed_targets(run(RunStatus.FAILED, "실패한 대상: KR:005930, US:AAPL"))
    assert targets == {"KR:005930", "US:AAPL"}
    assert queries.failed_targets(run(RunStatus.FAILED, "이전 실행이 중단됨")) == set()
    assert queries.failed_targets(run(RunStatus.SUCCESS, None)) == set()
    assert queries.failed_targets(None) == set()


def test_collect_page_shows_adapters_without_keys(client: TestClient) -> None:
    page = client.get("/admin/collect").text
    assert "fake_on" in page and "설정됨" in page
    assert "fake_off" in page and "미설정" in page
    assert "/admin/collect/adapters/fake_on/check" in page


def test_real_adapters_are_listed_and_key_is_hidden(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = config.model_copy(
        update={"kiwoom_app_key": "app-key-value", "kiwoom_secret_key": "secret-key-value"}
    )
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", [KiwoomAdapter, YahooAdapter])
    with TestClient(create_app(secret, run_scheduler=False)) as client:
        page = client.get("/admin/collect").text
    assert "kiwoom" in page and "yahoo" in page
    assert "app-key-value" not in page and "secret-key-value" not in page


def test_check_adapter_success(client: TestClient, fakes: dict[str, FakeAdapter]) -> None:
    response = client.post("/admin/collect/adapters/fake_on/check", headers=ORIGIN)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/admin/collect?notice=")
    assert "점검 성공: fake_on" in client.get(response.headers["location"]).text
    assert fakes["fake_on"].checked == 1


def test_check_adapter_failure_shows_kind_and_cause(
    client: TestClient, fakes: dict[str, FakeAdapter]
) -> None:
    fakes["fake_on"].error = AuthError("fake_on", "점검", "키가 만료되었습니다")
    response = client.post("/admin/collect/adapters/fake_on/check", headers=ORIGIN)
    assert response.status_code == 303
    page = client.get(response.headers["location"]).text
    assert "점검 실패: fake_on" in page and "auth" in page and "키가 만료되었습니다" in page


def test_check_adapter_unexpected_error_is_not_swallowed(
    app: FastAPI, fakes: dict[str, FakeAdapter]
) -> None:
    fakes["fake_on"].error = RuntimeError("예상하지 못한 오류")
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/admin/collect/adapters/fake_on/check", headers=ORIGIN)
    assert response.status_code == 500


def test_check_adapter_not_configured_is_not_called(
    client: TestClient, fakes: dict[str, FakeAdapter]
) -> None:
    response = client.post("/admin/collect/adapters/fake_off/check", headers=ORIGIN)
    assert response.status_code == 303
    assert "미설정이라 점검하지 않았습니다" in client.get(response.headers["location"]).text
    assert fakes["fake_off"].checked == 0


def test_check_adapter_unknown_is_404_and_needs_origin(
    client: TestClient, fakes: dict[str, FakeAdapter]
) -> None:
    assert client.post("/admin/collect/adapters/nope/check", headers=ORIGIN).status_code == 404
    assert client.post("/admin/collect/adapters/fake_on/check").status_code == 403
    assert fakes["fake_on"].checked == 0


def test_collect_page_shows_raw_response_only_for_format_change(
    app: FastAPI, client: TestClient, add_run: Callable[..., None]
) -> None:
    add_run(
        RunStatus.FAILED,
        error_kind=ErrorKind.TEMPORARY,
        error_message="응답 시간 초과",
        raw_response="temporary-raw",
    )
    assert "원본 응답" not in client.get("/admin/collect").text
    add_run(
        RunStatus.FAILED,
        error_kind=ErrorKind.FORMAT_CHANGED,
        error_message="필수 항목 누락",
        raw_response='{"rows": "<b>깨진 값</b>"}',
    )
    page = client.get("/admin/collect").text
    assert "<details>" in page and "원본 응답" in page
    assert "&lt;b&gt;깨진 값&lt;/b&gt;" in page and "<b>깨진 값</b>" not in page
    assert "temporary-raw" not in page


def test_collect_page_shows_format_change_on_success_run(
    app: FastAPI, client: TestClient, add_run: Callable[..., None]
) -> None:
    # 앞 어댑터가 형식 변경 오류를 냈지만 뒤 어댑터가 대신 받아 성공한 실행
    add_run(
        RunStatus.SUCCESS,
        row_count=7,
        error_kind=ErrorKind.FORMAT_CHANGED,
        error_message="kiwoom: 필수 항목 누락",
        raw_response='{"rows": "<b>깨진 값</b>"}',
    )
    page = client.get("/admin/collect").text
    assert "형식 변경(다른 어댑터가 대신 수집)" in page and "kiwoom: 필수 항목 누락" in page
    assert "<details>" in page and "&lt;b&gt;깨진 값&lt;/b&gt;" in page
    assert "error-box" not in page  # 실패 표시는 쓰지 않는다
    assert "수집 정상" in page  # 메뉴의 수집 상태는 실패로 세지 않는다
    failed = client.get("/admin/collect?failed=1").text
    assert "형식 변경(다른 어댑터가 대신 수집)" not in failed
    assert "실패한 수집 이력이 없습니다" in failed


def test_collect_page_plain_success_run_has_no_extra_row(
    app: FastAPI, client: TestClient, add_run: Callable[..., None]
) -> None:
    add_run(RunStatus.SUCCESS, row_count=7)
    page = client.get("/admin/collect").text
    assert "형식 변경" not in page and "<details>" not in page
