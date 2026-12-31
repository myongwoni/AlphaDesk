import datetime as dt
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from alpha_desk import queries, routing, web
from alpha_desk.adapters.bea import BeaAdapter
from alpha_desk.adapters.bls import BlsAdapter
from alpha_desk.adapters.dart import DartAdapter
from alpha_desk.adapters.ecos import EcosAdapter
from alpha_desk.adapters.edgar import EdgarAdapter
from alpha_desk.adapters.finnhub import FinnhubAdapter
from alpha_desk.adapters.fred import FredAdapter
from alpha_desk.adapters.gemini import GeminiAdapter
from alpha_desk.adapters.goldapi import GoldApiAdapter
from alpha_desk.adapters.kiwoom import KiwoomAdapter
from alpha_desk.adapters.naver import NaverAdapter
from alpha_desk.adapters.yahoo import YahooAdapter
from alpha_desk.config import Config
from alpha_desk.domain import (
    AuthError,
    Company,
    ErrorKind,
    Market,
    RunStatus,
    SymbolKind,
    TemporaryError,
)
from alpha_desk.models import CollectRun, PriceDaily, Symbol
from alpha_desk.scheduler import JOBS
from alpha_desk.web.app import create_app

ORIGIN = {"Origin": "http://127.0.0.1:8000"}
STATIC = Path(web.__file__).parent / "static"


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
        ("KR", "005930", " ", "이름을 입력해 주세요"),  # 기업 조회 어댑터가 없다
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


def test_register_existing_non_watch_symbol_takes_name_and_keeps_kind(
    app: FastAPI, client: TestClient
) -> None:
    with app.state.session_factory() as session:
        session.add(Symbol(market="KR", code="005930", name="원래이름", kind="etf", currency="KRW"))
        session.commit()
    # 종류를 고르지 않아 주식으로 왔어도 있던 종류는 바꾸지 않는다
    assert _register(client, "KR", "005930", "새이름").status_code == 303
    symbol = _symbol(app, "005930")
    assert (symbol.is_watch, symbol.name, symbol.kind) == (True, "새이름", "etf")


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


def test_watchlist_greys_cells_without_safe_filter(app: FastAPI, client: TestClient) -> None:
    _register(client, "KR", "005930", "삼성전자")
    on = client.get("/admin/watchlist").text
    # 켜진 종목은 일봉 출처가 없는 칸만 흐리게 적는다
    assert "<td>삼성전자<span" in on and '<td class="flat">-</td>' in on and "<td>켜짐</td>" in on
    symbol_id = _symbol(app, "005930").id
    client.post(f"/admin/watchlist/{symbol_id}/toggle", headers=ORIGIN)
    off = client.get("/admin/watchlist").text
    assert '<td class="flat">삼성전자<span' in off and '<td class="flat">꺼짐</td>' in off
    template = Path(web.__file__).parent / "templates" / "admin" / "watchlist.html"
    assert "|safe" not in template.read_text(encoding="utf-8")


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


class FakeCompanyAdapter(FakeAdapter):
    """정해 둔 기업을 돌려주고 조회한 코드를 적어 두는 가짜 기업 조회 어댑터."""

    def __init__(self, name: str, companies: dict[str, Company], available: bool = True) -> None:
        super().__init__(name, available)
        self.companies = companies
        self.asked: list[tuple[Market, str]] = []

    def company(self, market: Market, code: str) -> Company | None:
        self.asked.append((market, code))
        if self.error is not None:
            raise self.error
        return self.companies.get(code)


@pytest.fixture
def company_fakes(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> dict[str, FakeCompanyAdapter]:
    """연결 설정의 이름(`dart`, `edgar`)으로 가짜 기업 조회 어댑터를 등록한다.

    앱이 등록 표를 만든 뒤에 넣는다. 등록 뒤의 수집 작업은 가짜가 받지 못하므로 요청만 막는다.
    """
    adapters = {
        "dart": FakeCompanyAdapter(
            "dart", {"005930": Company(name="삼성전자", identifier="00126380")}
        ),
        "edgar": FakeCompanyAdapter(
            "edgar", {"AAPL": Company(name="Apple Inc.", identifier="0000320193")}
        ),
    }
    for name, adapter in adapters.items():
        monkeypatch.setitem(routing._adapters, name, adapter)
    monkeypatch.setattr(app.state.scheduler, "run_now", lambda _job, **_options: None)
    return adapters


@pytest.mark.parametrize(
    ("market", "code", "name", "column", "identifier"),
    [
        ("KR", "005930", "삼성전자", "dart_corp_code", "00126380"),
        ("US", "aapl", "Apple Inc.", "sec_cik", "0000320193"),
    ],
)
def test_register_without_name_fills_name_and_identifier(
    app: FastAPI,
    client: TestClient,
    company_fakes: dict[str, FakeCompanyAdapter],
    market: str,
    code: str,
    name: str,
    column: str,
    identifier: str,
) -> None:
    response = _register(client, market, code, " ")
    assert response.status_code == 303
    page = client.get(response.headers["location"]).text
    assert f"등록했습니다: {name} ({code.upper()})" in page
    assert f'value="{identifier}"' in page  # 표의 식별자 열
    symbol = _symbol(app, code.upper())
    assert (symbol.name, getattr(symbol, column), symbol.is_watch) == (name, identifier, True)
    adapter = company_fakes["dart" if market == "KR" else "edgar"]
    assert adapter.asked == [(Market(market), code.upper())]


def _assert_name_required(app: FastAPI, response: object, code: str) -> None:
    assert response.status_code == 400
    assert "이름을 입력해 주세요" in response.text
    assert f'value="{code}"' in response.text  # 넣은 값은 남는다
    with app.state.session_factory() as session:
        assert session.scalars(select(Symbol).where(Symbol.code == code)).all() == []
    assert _run_count(app) == 0


def test_register_without_name_not_found_is_400(
    app: FastAPI, client: TestClient, company_fakes: dict[str, FakeCompanyAdapter]
) -> None:
    _assert_name_required(app, _register(client, "KR", "069500", ""), "069500")
    assert company_fakes["dart"].asked == [(Market.KR, "069500")]


def test_register_without_name_adapter_error_is_400_and_logged(
    app: FastAPI,
    client: TestClient,
    company_fakes: dict[str, FakeCompanyAdapter],
    caplog: pytest.LogCaptureFixture,
) -> None:
    company_fakes["dart"].error = TemporaryError("dart", "company", "목록을 받지 못했습니다")
    with caplog.at_level("WARNING", logger="alpha_desk.web.admin"):
        response = _register(client, "KR", "005930", "")
    _assert_name_required(app, response, "005930")
    assert any("기업 조회 KR:005930: dart 실패" in record.message for record in caplog.records)


def test_register_without_name_unconfigured_adapter_is_400(
    app: FastAPI,
    client: TestClient,
    company_fakes: dict[str, FakeCompanyAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(company_fakes["edgar"], "_available", False)
    # 초기 데이터에 없는 티커다(있는 종목은 있던 이름으로 등록된다)
    _assert_name_required(app, _register(client, "US", "IBM", ""), "IBM")
    assert company_fakes["edgar"].asked == []  # 미설정인 어댑터는 부르지 않는다


def test_register_with_name_does_not_look_up(
    app: FastAPI, client: TestClient, company_fakes: dict[str, FakeCompanyAdapter]
) -> None:
    assert _register(client, "KR", "005930", "내가 붙인 이름").status_code == 303
    symbol = _symbol(app, "005930")
    assert (symbol.name, symbol.dart_corp_code) == ("내가 붙인 이름", None)
    assert company_fakes["dart"].asked == []


def test_register_seeded_us_stock_fills_identifier(
    app: FastAPI, client: TestClient, company_fakes: dict[str, FakeCompanyAdapter]
) -> None:
    # 초기 데이터가 관심종목이 아닌 종목으로 넣은 미장 후보다. 식별자가 비어 있다
    seeded = _symbol(app, "AAPL")
    assert (seeded.is_watch, seeded.name, seeded.sec_cik) == (False, "Apple", None)
    response = _register(client, "US", "AAPL", "")
    assert response.status_code == 303
    assert "등록했습니다: Apple Inc. (AAPL)" in client.get(response.headers["location"]).text
    symbol = _symbol(app, "AAPL")
    assert (symbol.id, symbol.is_watch, symbol.kind) == (seeded.id, True, "stock")
    assert (symbol.name, symbol.sec_cik) == ("Apple Inc.", "0000320193")
    assert company_fakes["edgar"].asked == [(Market.US, "AAPL")]


def test_register_auto_registered_kr_stock_fills_corp_code(
    app: FastAPI, client: TestClient, company_fakes: dict[str, FakeCompanyAdapter]
) -> None:
    # 테마 수집이 구성 종목을 관심종목이 아닌 주식으로 넣은 경우다
    with app.state.session_factory() as session:
        session.add(
            Symbol(market="KR", code="005930", name="삼성전자우", kind="stock", currency="KRW")
        )
        session.commit()
    assert _register(client, "KR", "005930", "").status_code == 303
    symbol = _symbol(app, "005930")
    assert (symbol.is_watch, symbol.name, symbol.dart_corp_code) == (True, "삼성전자", "00126380")
    assert company_fakes["dart"].asked == [(Market.KR, "005930")]


def test_register_existing_non_watch_symbol_not_found_keeps_name(
    app: FastAPI, client: TestClient, company_fakes: dict[str, FakeCompanyAdapter]
) -> None:
    # 기업 조회로 찾지 못해도 이미 있는 종목은 있던 이름으로 등록한다
    assert _register(client, "US", "MSFT", "").status_code == 303
    symbol = _symbol(app, "MSFT")
    assert (symbol.is_watch, symbol.name, symbol.sec_cik) == (True, "Microsoft", None)
    assert company_fakes["edgar"].asked == [(Market.US, "MSFT")]


def test_register_existing_non_watch_etf_takes_name_without_identifier(
    app: FastAPI, client: TestClient, company_fakes: dict[str, FakeCompanyAdapter]
) -> None:
    with app.state.session_factory() as session:
        session.add(Symbol(market="KR", code="005930", name="원래이름", kind="etf", currency="KRW"))
        session.commit()
    assert _register(client, "KR", "005930", "").status_code == 303
    symbol = _symbol(app, "005930")
    # 식별자는 주식에만 둔다. 종류는 있던 것을 따른다
    assert (symbol.is_watch, symbol.name, symbol.kind) == (True, "삼성전자", "etf")
    assert symbol.dart_corp_code is None


@pytest.mark.parametrize("turn_off", [False, True])
def test_register_watch_symbol_again_does_not_look_up(
    app: FastAPI,
    client: TestClient,
    company_fakes: dict[str, FakeCompanyAdapter],
    turn_off: bool,
) -> None:
    _register(client, "KR", "005930", "내가 붙인 이름")
    if turn_off:
        symbol_id = _symbol(app, "005930").id
        client.post(f"/admin/watchlist/{symbol_id}/toggle", headers=ORIGIN)
    response = _register(client, "KR", "005930", "")
    assert response.status_code == 303
    assert "이미 등록된 종목" in client.get(response.headers["location"]).text
    symbol = _symbol(app, "005930")
    assert (symbol.name, symbol.dart_corp_code) == ("내가 붙인 이름", None)
    assert symbol.is_active is not turn_off  # 껐던 관심종목을 다시 켜지 않는다
    assert company_fakes["dart"].asked == []


def _save_identifier(client: TestClient, symbol_id: int, identifier: str) -> object:
    path = f"/admin/watchlist/{symbol_id}/identifier"
    return client.post(path, data={"identifier": identifier}, headers=ORIGIN)


def test_watchlist_shows_identifier_column(app: FastAPI, client: TestClient) -> None:
    _register(client, "KR", "005930", "삼성전자")
    symbol_id = _symbol(app, "005930").id
    page = client.get("/admin/watchlist").text
    assert "<th>공시 식별자</th>" in page
    assert f"/admin/watchlist/{symbol_id}/identifier" in page
    assert 'name="identifier" value="" placeholder="-"' in page  # 없으면 `-`


@pytest.mark.parametrize(
    ("market", "code", "column", "entered", "saved"),
    [
        ("KR", "005930", "dart_corp_code", " 00126380 ", "00126380"),
        ("US", "AAPL", "sec_cik", "0000320193", "0000320193"),
        ("US", "AAPL", "sec_cik", "320193", "0000320193"),  # 10자리로 0을 채운다
    ],
)
def test_save_identifier(
    app: FastAPI, client: TestClient, market: str, code: str, column: str, entered: str, saved: str
) -> None:
    _register(client, market, code, "이름")
    response = _save_identifier(client, _symbol(app, code).id, entered)
    assert response.status_code == 303
    page = client.get(response.headers["location"]).text
    assert f"식별자를 저장했습니다({saved}): 이름 ({code})" in page
    assert f'value="{saved}"' in page
    assert getattr(_symbol(app, code), column) == saved


def test_save_identifier_empty_clears(app: FastAPI, client: TestClient) -> None:
    _register(client, "KR", "005930", "삼성전자")
    symbol_id = _symbol(app, "005930").id
    _save_identifier(client, symbol_id, "00126380")
    response = _save_identifier(client, symbol_id, " ")
    assert response.status_code == 303
    assert "식별자를 지웠습니다" in client.get(response.headers["location"]).text
    assert _symbol(app, "005930").dart_corp_code is None


@pytest.mark.parametrize(
    ("market", "code", "column", "entered", "expected"),
    [
        ("KR", "005930", "dart_corp_code", "1234567", "DART 고유번호는 숫자 8자리"),
        ("KR", "005930", "dart_corp_code", "123456789", "DART 고유번호는 숫자 8자리"),
        ("KR", "005930", "dart_corp_code", "1234567A", "DART 고유번호는 숫자 8자리"),
        ("US", "AAPL", "sec_cik", "12345678901", "SEC CIK는 숫자 1~10자리"),
        ("US", "AAPL", "sec_cik", "CIK320193", "SEC CIK는 숫자 1~10자리"),
    ],
)
def test_save_identifier_invalid_is_400(
    app: FastAPI,
    client: TestClient,
    market: str,
    code: str,
    column: str,
    entered: str,
    expected: str,
) -> None:
    _register(client, market, code, "이름")
    symbol_id = _symbol(app, code).id
    _save_identifier(client, symbol_id, "12345678")
    response = _save_identifier(client, symbol_id, entered)
    assert response.status_code == 400
    assert expected in response.text
    assert f'value="{entered}"' in response.text  # 넣은 값은 남는다
    assert getattr(_symbol(app, code), column) in ("12345678", "0012345678")


def test_save_identifier_index_unknown_or_non_watch_is_404(
    app: FastAPI, client: TestClient
) -> None:
    with app.state.session_factory() as session:
        kospi = session.scalars(select(Symbol).where(Symbol.code == "KOSPI")).one()
        kospi.is_watch = True  # 관심 표시가 켜져 있어도 지수는 받지 않는다
        session.add(Symbol(market="KR", code="000660", name="비관심", kind="stock", currency="KRW"))
        session.commit()
    for code in ("KOSPI", "000660"):
        assert _save_identifier(client, _symbol(app, code).id, "00126380").status_code == 404
        assert _symbol(app, code).dart_corp_code is None
    assert _save_identifier(client, 9999, "00126380").status_code == 404


def test_save_identifier_without_origin_is_403(app: FastAPI, client: TestClient) -> None:
    _register(client, "KR", "005930", "삼성전자")
    path = f"/admin/watchlist/{_symbol(app, '005930').id}/identifier"
    assert client.post(path, data={"identifier": "00126380"}).status_code == 403
    assert _symbol(app, "005930").dart_corp_code is None


def _run_count(app: FastAPI) -> int:
    with app.state.session_factory() as session:
        return session.scalar(select(func.count()).select_from(CollectRun))


def test_collect_page_without_runs_shows_guide(client: TestClient) -> None:
    page = client.get("/admin/collect").text
    assert "이력·뉴스 정리" in page and "매일 04:00" in page and "지금 실행" in page
    assert "수집 이력이 없습니다" in page


def test_collect_page_shows_history(
    app: FastAPI, client: TestClient, add_run: Callable[..., None]
) -> None:
    add_run(RunStatus.SUCCESS, row_count=7)
    page = client.get("/admin/collect").text
    assert "<td>26/12/24 18:04</td>" in page  # 한국시간
    assert '<td data-role="started">26/12/24 18:04</td>' in page  # 작업 표의 마지막 실행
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


def test_run_now_while_running_runs_after_it_ends(app: FastAPI, client: TestClient) -> None:
    scheduler = app.state.scheduler
    lock = scheduler._locks["cleanup"]
    assert lock.acquire(blocking=False)  # 다른 곳에서 실행 중인 상태를 만든다
    try:
        response = client.post("/admin/collect/cleanup/run", headers=ORIGIN)
        assert response.status_code == 303
        page = client.get(response.headers["location"]).text
        assert "끝난 뒤 다시 실행합니다" in page and "disabled" in page
        assert _run_count(app) == 0  # 실행 중에는 겹쳐 실행하지 않는다
    finally:
        lock.release()
    scheduler._run_requested("cleanup")  # 실행이 끝나면서 하는 일이다
    assert _run_count(app) == 1


def _record_requests(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, dict[str, object]]]:
    """`run_now`를 실행하지 않고 받은 (작업 이름, 인자)를 적어 두게 바꾼다."""
    requested: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        app.state.scheduler, "run_now", lambda job, **options: requested.append((job, options))
    )
    return requested


def test_run_now_unknown_job_is_404(app: FastAPI, client: TestClient) -> None:
    assert client.post("/admin/collect/nope/run", headers=ORIGIN).status_code == 404
    assert _run_count(app) == 0


def test_run_now_without_origin_is_403(app: FastAPI, client: TestClient) -> None:
    assert client.post("/admin/collect/cleanup/run").status_code == 403
    assert _run_count(app) == 0


def test_collect_page_shows_manual_jobs_without_run_button(client: TestClient) -> None:
    page = client.get("/admin/collect").text
    for job, label in (
        ("rejudge_kr", "국장 주도 섹터 재계산"),
        ("rejudge_us", "미장 주도 섹터 재계산"),
    ):
        row = page.split(f'<tr data-job="{job}">')[1].split("</tr>")[0]
        assert f"<td>{label}</td>" in row and "<td>수동</td>" in row
        assert "<form" not in row and "지금 실행" not in row
        assert f"/admin/collect/{job}/run" not in page
    assert page.count('type="submit" data-role="run"') == len(JOBS) - 2
    # 5초 갱신 스크립트는 단추 없는 줄에서 멈추지 않는다
    assert "if (!button) return;" in page


def test_run_now_manual_job_is_400(app: FastAPI, client: TestClient) -> None:
    response = client.post("/admin/collect/rejudge_us/run", headers=ORIGIN)
    assert response.status_code == 400
    assert "수집 상태 화면에서 실행하지 않는 작업입니다: 미장 주도 섹터 재계산" in response.text
    assert _run_count(app) == 0


def test_register_requests_market_collect_job(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested = _record_requests(app, monkeypatch)
    _register(client, "KR", "005930", "삼성전자")
    _register(client, "US", "AAPL", "Apple")
    _register(client, "KR", "005930", "삼성전자")  # 이미 등록된 종목은 실행하지 않는다
    _register(client, "KR", "bad", "이름")  # 저장하지 않은 요청도 실행하지 않는다
    # 주식이면 일봉과 함께 그 시장의 공시와 재무도 받는다. 재무는 없는 종목만 받는다.
    # 수집 작업은 섹터 수집과 판정을 하지 않게 부른다(국장은 테마 전체를 다시 받는다)
    assert requested == [
        ("collect_kr", {"bars_only": True}),
        ("disclosures_kr", {}),
        ("financials", {"only_new": True}),
        ("collect_us", {"bars_only": True}),
        ("disclosures_us", {}),
        ("financials", {"only_new": True}),
    ]


def test_register_existing_etf_requests_collect_job_only(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with app.state.session_factory() as session:
        session.add(
            Symbol(market="KR", code="069500", name="KODEX 200", kind="etf", currency="KRW")
        )
        session.commit()
    requested = _record_requests(app, monkeypatch)
    assert _register(client, "KR", "069500", "KODEX 200").status_code == 303
    assert requested == [("collect_kr", {"bars_only": True})]  # ETF는 공시와 재무를 받지 않는다


def test_register_while_collect_running_still_requests(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested = _record_requests(app, monkeypatch)
    monkeypatch.setattr(app.state.scheduler, "running_jobs", lambda: ["collect_kr"])
    response = _register(client, "KR", "005930", "삼성전자")
    # 실행 중인 작업도 요청한다. 끝난 뒤 다시 실행하는 일은 스케줄러가 맡는다
    assert response.status_code == 303
    assert [job for job, _ in requested] == ["collect_kr", "disclosures_kr", "financials"]
    assert "적재 중" in client.get("/admin/watchlist").text


def test_register_while_jobs_running_collects_after_they_end(
    app: FastAPI, client: TestClient
) -> None:
    scheduler = app.state.scheduler
    jobs = ("collect_kr", "disclosures_kr", "financials")
    for job in jobs:  # 세 작업이 다른 곳에서 실행 중인 상태를 만든다
        assert scheduler._locks[job].acquire(blocking=False)
    try:
        assert _register(client, "KR", "005930", "삼성전자").status_code == 303
        assert _run_count(app) == 0
    finally:
        for job in jobs:
            scheduler._locks[job].release()
    for job in jobs:
        scheduler._run_requested(job)  # 실행이 끝나면서 하는 일이다
    with app.state.session_factory() as session:
        ran = session.scalars(select(CollectRun.job).order_by(CollectRun.id)).all()
    assert ran == list(jobs)  # 요청이 버려지지 않고 한 번씩 실행된다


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
    assert "완료" in page and "~ 26/12/23" in page and "kiwoom" in page
    assert "적재 중" in page and "badge fail" in page and "대기" in page


def test_failed_targets_reads_only_failed_target_message() -> None:
    def run(status: RunStatus, message: str | None) -> CollectRun:
        return CollectRun(job="collect_kr", status=status, error_message=message)

    targets = queries.failed_targets(run(RunStatus.FAILED, "실패한 대상: KR:005930, US:AAPL"))
    assert targets == {"KR:005930", "US:AAPL"}
    # 다음 줄에 덧붙인 알림 실패 문구는 대상으로 읽지 않는다
    noted = run(RunStatus.FAILED, "실패한 대상: KR:005930, US:AAPL\n알림 실패: telegram(급등락)")
    assert queries.failed_targets(noted) == {"KR:005930", "US:AAPL"}
    assert queries.failed_targets(run(RunStatus.FAILED, "터짐\n알림 실패: 내부 오류")) == set()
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


def test_dart_and_edgar_are_listed_with_check_and_values_are_hidden(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = config.model_copy(
        update={"dart_api_key": "dart-key-value", "edgar_contact": "contact@example.com"}
    )
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", [DartAdapter, EdgarAdapter])
    with TestClient(create_app(secret, run_scheduler=False)) as client:
        page = client.get("/admin/collect").text
    assert page.count("설정됨") == 2
    for name in ("dart", "edgar"):
        assert f"/admin/collect/adapters/{name}/check" in page
    assert "dart-key-value" not in page and "contact@example.com" not in page
    # 키와 연락처가 없으면 미설정으로 나온다
    with TestClient(create_app(config, run_scheduler=False)) as client:
        page = client.get("/admin/collect").text
    assert page.count("미설정") >= 2 and "설정됨" not in page


def test_macro_and_event_adapters_are_listed_with_check_and_values_are_hidden(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    values = {
        "ecos_api_key": "ecos-key-value",
        "fred_api_key": "fred-key-value",
        "goldapi_api_key": "gold-key-value",
        "user_email": "someone@example.com",
    }
    factories = [EcosAdapter, FredAdapter, GoldApiAdapter, BlsAdapter, BeaAdapter]
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", factories)
    with TestClient(create_app(config.model_copy(update=values), run_scheduler=False)) as client:
        page = client.get("/admin/collect").text
    assert page.count("설정됨") == 5
    for name in ("ecos", "fred", "goldapi", "bls", "bea"):
        assert f"/admin/collect/adapters/{name}/check" in page
    for value in values.values():
        assert value not in page
    # 키와 연락처가 없으면 미설정이다. `bea`만 설정이 필요 없다
    with TestClient(create_app(config, run_scheduler=False)) as client:
        page = client.get("/admin/collect").text
    assert page.count("미설정") >= 4 and page.count("설정됨") == 1


def test_news_jobs_and_adapters_are_listed_and_values_are_hidden(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    values = {
        "naver_client_id": "naver-id-value",
        "naver_client_secret": "naver-secret-value",
        "finnhub_api_key": "finnhub-key-value",
        "gemini_api_key": "gemini-key-value",
    }
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", [NaverAdapter, FinnhubAdapter, GeminiAdapter])
    with TestClient(create_app(config.model_copy(update=values), run_scheduler=False)) as client:
        page = client.get("/admin/collect").text
    for name, label, schedule in (
        ("news", "뉴스", "매일 07:00, 12:00, 18:00"),
        ("briefing_kr", "국장 브리핑", "mon-fri 19:00"),
        ("briefing_us", "미장 브리핑", "tue-sat 08:00"),
    ):
        assert f'<tr data-job="{name}">' in page and f"<td>{label}</td>" in page
        assert f"<td>{schedule}</td>" in page
        assert f'action="/admin/collect/{name}/run"' in page
    assert page.count("설정됨") == 3
    for name in ("naver", "finnhub", "gemini"):
        assert f"/admin/collect/adapters/{name}/check" in page
    for value in values.values():
        assert value not in page
    # 키가 없으면 셋 다 미설정이다
    with TestClient(create_app(config, run_scheduler=False)) as client:
        page = client.get("/admin/collect").text
    assert page.count("미설정") >= 3 and "설정됨" not in page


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


def test_collect_page_shows_alert_failure_of_success_run(
    app: FastAPI, client: TestClient, add_run: Callable[..., None]
) -> None:
    # 수집은 성공했지만 알림을 보내지 못한 실행. 이력에는 덧붙인 문구만 남는다
    add_run(
        RunStatus.SUCCESS,
        row_count=7,
        error_message="알림 실패: telegram(공시)\n알림 실패: discord(급등락)",
    )
    page = client.get("/admin/collect").text
    assert '<span class="badge warn">알림 실패</span> telegram(공시)</p>' in page
    assert '<span class="badge warn">알림 실패</span> discord(급등락)</p>' in page
    assert "error-box" not in page  # 작업은 실패가 아니다
    assert "수집 정상" in page
    # "실패만 보기"는 작업의 실패만 고른다
    failed = client.get("/admin/collect?failed=1").text
    assert "telegram(공시)" not in failed and "실패한 수집 이력이 없습니다" in failed


def test_collect_page_shows_cause_and_alert_failure_of_failed_run(
    app: FastAPI, client: TestClient, add_run: Callable[..., None]
) -> None:
    add_run(
        RunStatus.FAILED,
        error_message="실패한 대상: KR:000010, KR:000020\n알림 실패: telegram(급등락)",
    )
    page = client.get("/admin/collect?failed=1").text
    assert '<p class="error-box">실패한 대상: KR:000010, KR:000020</p>' in page
    assert '<span class="badge warn">알림 실패</span> telegram(급등락)</p>' in page


def test_collect_page_keeps_lines_and_escapes_run_message(
    app: FastAPI, client: TestClient, add_run: Callable[..., None]
) -> None:
    add_run(
        RunStatus.FAILED,
        error_kind=ErrorKind.UNEXPECTED,
        error_message="첫 줄 <b>굵게</b>\n둘째 줄\n알림 실패: <i>discord</i>(공시)",
    )
    page = client.get("/admin/collect").text
    # 원인의 줄바꿈은 그대로 두고 CSS(`white-space: pre-line`)가 줄마다 보여 준다
    assert "<b>unexpected</b> · 첫 줄 &lt;b&gt;굵게&lt;/b&gt;\n둘째 줄</p>" in page
    assert "알림 실패</span> &lt;i&gt;discord&lt;/i&gt;(공시)</p>" in page
    assert "<b>굵게</b>" not in page and "<i>discord</i>" not in page
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    box = re.search(r"\.error-box \{(.*?)\}", css, re.DOTALL)
    assert box is not None and "white-space: pre-line" in box.group(1)


def test_collect_page_plain_success_run_has_no_extra_row(
    app: FastAPI, client: TestClient, add_run: Callable[..., None]
) -> None:
    add_run(RunStatus.SUCCESS, row_count=7)
    page = client.get("/admin/collect").text
    assert "형식 변경" not in page and "<details>" not in page


def _history_jobs(page: str) -> list[str]:
    """수집 이력 표의 줄마다 작업 이름 칸의 글자."""
    history = page.split("<h2>수집 이력")[1]
    return re.findall(r"<tr>\s*<td>[^<]*</td>\s*<td>([^<]*)</td>", history)


def test_collect_page_filters_history_by_job(app: FastAPI, client: TestClient) -> None:
    # 공시 작업의 이력이 100건을 넘어 전체 보기에서는 다른 작업이 밀려난다
    _add_collect_run(app, "collect_kr", RunStatus.FAILED, error_message="일봉 실패")
    for _ in range(101):
        _add_collect_run(app, "disclosures_kr", RunStatus.SUCCESS)
    everything = client.get("/admin/collect").text
    assert _history_jobs(everything) == ["국내 공시"] * 100
    assert '<option value="">전체</option>' in everything and " selected>" not in everything
    assert '<option value="collect_kr">국내 수집 (collect_kr)</option>' in everything
    page = client.get("/admin/collect?job=collect_kr").text
    assert _history_jobs(page) == ["국내 수집"] and "일봉 실패" in page
    # 고른 작업이 선택된 채로 남고, 실패만 보기 링크가 작업을 지킨다
    assert '<option value="collect_kr" selected>국내 수집 (collect_kr)</option>' in page
    assert page.count(" selected>") == 1
    assert 'href="/admin/collect?failed=1&amp;job=collect_kr"' in page
    both = client.get("/admin/collect?job=disclosures_kr&failed=1").text
    assert _history_jobs(both) == [] and "실패한 수집 이력이 없습니다" in both
    assert '<input type="hidden" name="failed" value="1">' in both
    assert 'href="/admin/collect?job=disclosures_kr"' in both
    assert '<option value="disclosures_kr" selected>' in both


def test_collect_page_unknown_job_filter_shows_everything(app: FastAPI, client: TestClient) -> None:
    _add_collect_run(app, "collect_kr", RunStatus.SUCCESS)
    _add_collect_run(app, "nope", RunStatus.SUCCESS)  # 작업 표에서 빠진 옛 작업의 이력
    response = client.get("/admin/collect?job=nope")
    assert response.status_code == 200
    assert _history_jobs(response.text) == ["nope", "국내 수집"]
    assert " selected>" not in response.text and "job=nope" not in response.text
    with app.state.session_factory() as session:
        assert [run.job for run in queries.recent_runs(session, job="collect_kr")] == ["collect_kr"]
        assert len(queries.recent_runs(session, limit=1)) == 1


def _register_kind(client: TestClient, market: str, code: str, name: str, kind: str) -> object:
    data = {"market": market, "code": code, "name": name, "kind": kind}
    return client.post("/admin/watchlist", data=data, headers=ORIGIN)


def test_register_etf_saves_kind_and_requests_collect_job_only(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested = _record_requests(app, monkeypatch)
    response = _register_kind(client, "KR", "069500", "KODEX 200", "etf")
    assert response.status_code == 303
    assert _symbol(app, "069500").kind == SymbolKind.ETF
    assert requested == [("collect_kr", {"bars_only": True})]  # ETF는 일봉만 받는다
    assert _register(client, "KR", "005930", "삼성전자").status_code == 303
    assert _symbol(app, "005930").kind == SymbolKind.STOCK  # 종류를 보내지 않으면 주식이다
    page = client.get("/admin/watchlist").text
    assert (
        '<option value="stock">주식</option>' in page and '<option value="etf">ETF</option>' in page
    )
    assert '<span class="sub">069500 · ETF</span>' in page  # 표에 종류를 적는다
    assert '<span class="sub">005930</span>' in page
    # 대시보드의 공시 수는 `-`이고, 상세에는 수급·실적·공시 구역이 없다
    dashboard = client.get("/").text
    row = re.search(r"<tr>\s*<td[^>]*><a[^>]*>KODEX 200</a>.*?</tr>", dashboard, re.DOTALL)
    assert row is not None
    cells = re.findall(r'<td class="num[^>]*>([^<]*)</td>', row.group(0))
    assert cells[-2:] == ["-", "-"]  # 신규 공시, 뉴스
    detail = client.get("/symbols/KR/069500").text
    for word in ("수급", "실적", "공시", 'id="earnings"', 'id="disclosures"', "flow-chart"):
        assert word not in detail


@pytest.mark.parametrize("kind", ["index", "bond"])  # 빈 값은 보내지 않은 것과 같아 주식이다
def test_register_unknown_kind_is_400(app: FastAPI, client: TestClient, kind: str) -> None:
    response = _register_kind(client, "KR", "005930", "삼성전자", kind)
    assert response.status_code == 400 and "종류: 종류를 고르세요" in response.text
    with app.state.session_factory() as session:
        assert session.scalars(select(Symbol).where(Symbol.code == "005930")).all() == []


def test_register_etf_without_name_uses_found_name_only(
    app: FastAPI, client: TestClient, company_fakes: dict[str, FakeCompanyAdapter]
) -> None:
    # ETF는 이름이 비었을 때만 찾고, 찾은 식별자는 저장하지 않는다
    assert _register_kind(client, "KR", "005930", "", "etf").status_code == 303
    symbol = _symbol(app, "005930")
    assert (symbol.name, symbol.kind, symbol.dart_corp_code) == ("삼성전자", "etf", None)
    response = _register_kind(client, "KR", "069500", "", "etf")
    assert response.status_code == 400 and "이름을 입력해 주세요" in response.text
    assert '<option value="etf" selected>ETF</option>' in response.text  # 고른 종류는 남는다
    assert _register_kind(client, "KR", "069500", "KODEX 200", "etf").status_code == 303
    assert company_fakes["dart"].asked == [(Market.KR, "005930"), (Market.KR, "069500")]


def test_register_existing_symbol_keeps_kind(app: FastAPI, client: TestClient) -> None:
    with app.state.session_factory() as session:
        session.add(Symbol(market="KR", code="069500", name="원래ETF", kind="etf", currency="KRW"))
        session.add(
            Symbol(market="KR", code="000660", name="원래주식", kind="stock", currency="KRW")
        )
        session.commit()
    assert _register_kind(client, "KR", "069500", "", "stock").status_code == 303
    assert _register_kind(client, "KR", "000660", "", "etf").status_code == 303
    assert (_symbol(app, "069500").kind, _symbol(app, "000660").kind) == ("etf", "stock")
    assert _symbol(app, "069500").is_watch and _symbol(app, "000660").is_watch


@pytest.mark.parametrize(
    ("market", "code", "identifier"),
    [("KR", "005930", "126380"), ("KR", "005930", "0012638A"), ("US", "AAPL", "CIK0000320193")],
)
def test_register_with_malformed_found_identifier_saves_name_only(
    app: FastAPI,
    client: TestClient,
    company_fakes: dict[str, FakeCompanyAdapter],
    caplog: pytest.LogCaptureFixture,
    market: str,
    code: str,
    identifier: str,
) -> None:
    adapter = company_fakes["dart" if market == "KR" else "edgar"]
    adapter.companies[code] = Company(name="찾은이름", identifier=identifier)
    with caplog.at_level("WARNING", logger="alpha_desk.web.admin"):
        assert _register(client, market, code, "").status_code == 303
    symbol = _symbol(app, code)
    assert (symbol.name, symbol.dart_corp_code, symbol.sec_cik) == ("찾은이름", None, None)
    assert any("받은 식별자를 저장하지 않음" in record.message for record in caplog.records)


def test_save_identifier_requests_disclosure_and_financial_jobs(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(client, "KR", "005930", "삼성전자")
    _register(client, "US", "AAPL", "Apple")
    _register_kind(client, "KR", "069500", "KODEX 200", "etf")
    kr, us, etf = (_symbol(app, code).id for code in ("005930", "AAPL", "069500"))
    requested = _record_requests(app, monkeypatch)
    wanted_kr = [("disclosures_kr", {}), ("financials", {"only_new": True})]
    assert _save_identifier(client, kr, "00126380").status_code == 303  # 새로 생김
    assert requested == wanted_kr
    assert _save_identifier(client, kr, "00126380").status_code == 303  # 같은 값은 요청하지 않는다
    assert _save_identifier(client, kr, "1234567").status_code == 400  # 저장하지 않은 값
    assert requested == wanted_kr
    assert _save_identifier(client, kr, "00126381").status_code == 303  # 바뀜
    assert requested == wanted_kr * 2
    assert _save_identifier(client, kr, "").status_code == 303  # 지우기는 요청하지 않는다
    assert requested == wanted_kr * 2
    del requested[:]
    assert _save_identifier(client, us, "320193").status_code == 303
    assert requested == [("disclosures_us", {}), ("financials", {"only_new": True})]
    assert _save_identifier(client, us, "0000320193").status_code == 303  # 0을 채우면 같은 값이다
    assert _save_identifier(client, etf, "00111111").status_code == 303  # ETF는 받을 것이 없다
    assert len(requested) == 2


@pytest.mark.parametrize("entered", ["0", "0000000000"])
def test_save_identifier_zero_cik_is_400(app: FastAPI, client: TestClient, entered: str) -> None:
    _register(client, "US", "AAPL", "Apple")
    response = _save_identifier(client, _symbol(app, "AAPL").id, entered)
    assert (
        response.status_code == 400 and "SEC CIK는 0일 수 없습니다: Apple (AAPL)" in response.text
    )
    assert f'value="{entered}"' in response.text
    assert _symbol(app, "AAPL").sec_cik is None


def test_save_identifier_same_value_for_two_symbols_is_saved(
    app: FastAPI, client: TestClient
) -> None:
    # 한 회사의 두 종목(GOOG와 GOOGL)은 식별자가 같다
    _register(client, "US", "GOOGL", "Alphabet A")
    _register(client, "US", "GOOG", "Alphabet C")
    first, second = _symbol(app, "GOOGL").id, _symbol(app, "GOOG").id
    assert _save_identifier(client, first, "1652044").status_code == 303
    response = _save_identifier(client, second, "1652044")
    assert response.status_code == 303
    assert "다른 종목이 쓰는 식별자" not in client.get(response.headers["location"]).text
    assert _symbol(app, "GOOGL").sec_cik == "0001652044"
    assert _symbol(app, "GOOG").sec_cik == "0001652044"
