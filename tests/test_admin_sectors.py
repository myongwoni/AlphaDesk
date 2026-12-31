"""관리의 섹터 그룹 화면: 거르기, 끄기·켜기, 사용자 정의 그룹과 구성 편집."""

import datetime as dt
import re
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from alpha_desk import models, routing
from alpha_desk.collectors import JobContext, sectors
from alpha_desk.domain import Company, LeadingStatus, Market, SectorGroupKind, SymbolKind

ORIGIN = {"Origin": "http://127.0.0.1:8000"}
START = dt.date(2026, 12, 21)
BUSY = "수집이 도는 중입니다. 끝난 뒤 다시 하세요"


class FakeCompanyAdapter:
    """정해 둔 기업을 돌려주고 조회한 코드를 적어 두는 가짜 기업 조회 어댑터."""

    def __init__(self, name: str, companies: dict[str, Company]) -> None:
        self.name = name
        self.companies = companies
        self.asked: list[str] = []

    def available(self) -> bool:
        return True

    def company(self, market: Market, code: str) -> Company | None:
        self.asked.append(code)
        return self.companies.get(code)


@pytest.fixture(autouse=True)
def no_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    """실제 어댑터를 등록하지 않는다. 앱을 만들기 전에 바꿔야 하므로 항상 먼저 실행한다."""
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", [])


@pytest.fixture
def companies(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeCompanyAdapter]:
    """연결 설정의 이름(`dart`, `edgar`)으로 가짜 기업 조회 어댑터를 등록한다."""
    adapters = {
        "dart": FakeCompanyAdapter("dart", {"005930": Company(name="삼성전자", identifier="1")}),
        "edgar": FakeCompanyAdapter("edgar", {"IBM": Company(name="IBM Corp", identifier="2")}),
    }
    for name, adapter in adapters.items():
        monkeypatch.setitem(routing._adapters, name, adapter)
    return adapters


@pytest.fixture
def requested(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """`run_now`를 실행하지 않고 요청받은 작업 이름을 적어 둔다."""
    names: list[str] = []
    monkeypatch.setattr(app.state.scheduler, "run_now", lambda job, **_options: names.append(job))
    return names


def _add_group(
    app: FastAPI,
    market: Market,
    kind: SectorGroupKind,
    name: str,
    codes: tuple[str, ...] = (),
    active: bool = True,
) -> int:
    """그룹과 구성 종목을 넣는다. 없는 종목은 관심종목이 아닌 주식으로 만든다."""
    currency = "KRW" if market == Market.KR else "USD"
    with app.state.session_factory() as session:
        group = models.SectorGroup(market=market, kind=kind, name=name, is_active=active)
        session.add(group)
        session.flush()
        for code in codes:
            symbol = session.scalar(
                select(models.Symbol).where(
                    models.Symbol.market == market, models.Symbol.code == code
                )
            )
            if symbol is None:
                symbol = models.Symbol(
                    market=market, code=code, name=code, kind="stock", currency=currency
                )
                session.add(symbol)
                session.flush()
            session.add(models.SectorMember(group_id=group.id, symbol_id=symbol.id))
        session.commit()
        return group.id


def _group(app: FastAPI, market: Market, name: str) -> models.SectorGroup | None:
    with app.state.session_factory() as session:
        return session.scalar(
            select(models.SectorGroup).where(
                models.SectorGroup.market == market, models.SectorGroup.name == name
            )
        )


def _members(app: FastAPI, group_id: int) -> set[str]:
    with app.state.session_factory() as session:
        return set(
            session.scalars(
                select(models.Symbol.code)
                .join(models.SectorMember, models.SectorMember.symbol_id == models.Symbol.id)
                .where(models.SectorMember.group_id == group_id)
            )
        )


def _symbol(app: FastAPI, market: Market, code: str) -> models.Symbol | None:
    with app.state.session_factory() as session:
        return session.scalar(
            select(models.Symbol).where(models.Symbol.market == market, models.Symbol.code == code)
        )


def _count(app: FastAPI, model: type[models.Base], *conditions: object) -> int:
    with app.state.session_factory() as session:
        return session.scalar(select(func.count()).select_from(model).where(*conditions)) or 0


def _active(app: FastAPI, *group_ids: int) -> list[bool]:
    with app.state.session_factory() as session:
        return [session.get_one(models.SectorGroup, group_id).is_active for group_id in group_ids]


def _add_values(app: FastAPI, group_id: int, days: int = 2) -> None:
    """그 그룹의 일간 값과 기간 수익률을 `days`일 치 넣는다."""
    with app.state.session_factory() as session:
        for offset in range(days):
            day = START + dt.timedelta(days=offset)
            session.add(models.SectorDaily(group_id=group_id, date=day, change_pct=1.0))
            session.add(models.SectorReturn(group_id=group_id, date=day, days=20, return_pct=5.0))
        session.commit()


def _value_counts(app: FastAPI, group_id: int) -> tuple[int, int]:
    return (
        _count(app, models.SectorDaily, models.SectorDaily.group_id == group_id),
        _count(app, models.SectorReturn, models.SectorReturn.group_id == group_id),
    )


@contextmanager
def _running(app: FastAPI, job: str) -> Iterator[None]:
    """그 작업이 다른 곳에서 실행 중인 상태를 만든다."""
    lock = app.state.scheduler._locks[job]
    assert lock.acquire(blocking=False)
    try:
        yield
    finally:
        lock.release()


def _query(response: object) -> dict[str, str]:
    """303 응답이 돌아가는 주소의 인자."""
    assert response.status_code == 303
    parts = urlsplit(response.headers["location"])
    assert parts.path == "/admin/sectors"
    return {key: values[0] for key, values in parse_qs(parts.query).items()}


@pytest.fixture
def themes(app: FastAPI) -> dict[str, int]:
    """국장 그룹 셋: 켜진 테마, 꺼진 테마, 사용자 정의 그룹."""
    return {
        "조선": _add_group(
            app, Market.KR, SectorGroupKind.THEME, "조선", ("000101", "000102", "000103")
        ),
        "조선기자재": _add_group(
            app, Market.KR, SectorGroupKind.THEME, "조선기자재", ("000101",), active=False
        ),
        "조방원": _add_group(
            app, Market.KR, SectorGroupKind.CUSTOM, "조방원", ("000101", "000201")
        ),
    }


# --- 목록 ---


def test_sectors_page_lists_seeded_us_groups(client: TestClient) -> None:
    page = client.get("/admin/sectors?market=US")
    assert page.status_code == 200
    assert "기술" in page.text and "XLK" in page.text and "후보 편집" in page.text
    assert "켜짐 25 · 꺼짐 0" in page.text and "25개 중 25개 표시" in page.text
    assert "data-check-all" in page.text and "data-sortable" in page.text


def test_sectors_page_without_groups_shows_guide(client: TestClient) -> None:
    page = client.get("/admin/sectors")  # 기본은 국장이다
    assert page.status_code == 200 and "섹터 그룹이 없습니다" in page.text
    assert "사용자 정의 그룹 만들기" in page.text


@pytest.mark.parametrize(
    ("query", "shown"),
    [
        ("", {"조선", "조선기자재", "조방원"}),
        ("q=조선", {"조선", "조선기자재"}),
        ("kind=custom", {"조방원"}),
        ("state=off", {"조선기자재"}),
        ("state=on&kind=theme", {"조선"}),
        ("q=없는이름", set()),
        ("state=nope", {"조선", "조선기자재", "조방원"}),  # 모르는 상태는 전체로 본다
    ],
)
def test_sectors_page_filters_by_name_kind_and_state(
    client: TestClient, themes: dict[str, int], query: str, shown: set[str]
) -> None:
    page = client.get(f"/admin/sectors?market=KR&{query}").text
    assert {name for name, group_id in themes.items() if f'data-group="{group_id}"' in page} == (
        shown
    )
    assert f"3개 중 {len(shown)}개 표시" in page
    assert "켜짐 2 · 꺼짐 1" in page  # 거른 것과 상관없이 시장 전체를 센다


def test_sectors_page_marks_leading_group_and_edit_buttons(
    app: FastAPI, client: TestClient, themes: dict[str, int]
) -> None:
    with app.state.session_factory() as session:
        session.add(
            models.LeadingSectorDaily(
                market=Market.KR,
                date=START,
                group_id=themes["조선"],
                rank=1,
                score=100.0,
                status=LeadingStatus.NEW,
                streak_days=1,
            )
        )
        session.commit()
    page = client.get("/admin/sectors?market=KR").text
    assert page.count('<span class="badge new">주도</span>') == 1
    assert page.count("종목 편집</a>") == 1  # 테마에는 편집 단추가 없다
    assert "2026-" not in page and "|safe" not in page


def test_sectors_page_unknown_market_or_kind_is_400(
    app: FastAPI, client: TestClient, themes: dict[str, int]
) -> None:
    assert client.get("/admin/sectors?market=JP").status_code == 400
    # 섹터 화면(`/sectors`)과 같다
    response = client.get("/admin/sectors?kind=industry")
    assert response.status_code == 400 and "알 수 없는 종류입니다: industry" in response.text
    # 끄기·켜기도 모르는 종류가 오면 바꾸지 않는다
    data = {"kind": "industry"}
    response = client.post(f"/admin/sectors/{themes['조선']}/toggle", data=data, headers=ORIGIN)
    assert response.status_code == 400 and _active(app, themes["조선"]) == [True]


def test_sectors_page_uses_first_50_characters_of_query(app: FastAPI, client: TestClient) -> None:
    group_id = _add_group(app, Market.KR, SectorGroupKind.CUSTOM, "가" * 50)
    page = client.get(f"/admin/sectors?q={'가' * 60}")  # 섹터 화면(`/sectors`)과 같이 잘라 쓴다
    assert page.status_code == 200 and f'data-group="{group_id}"' in page.text
    assert f'name="q" value="{"가" * 50}"' in page.text


def test_sectors_page_escapes_group_name_notice_and_query(app: FastAPI, client: TestClient) -> None:
    script = "<script>alert(1)</script>"
    group_id = _add_group(app, Market.KR, SectorGroupKind.CUSTOM, script, ("000101",))
    params = {"market": "KR", "q": "<script>", "notice": script, "edit": str(group_id)}
    page = client.get("/admin/sectors", params=params)
    assert page.status_code == 200 and f'data-group="{group_id}"' in page.text
    # `<script>`는 공통 틀의 것 하나뿐이다
    assert script not in page.text and page.text.count("<script>") == 1
    assert page.text.count("&lt;script&gt;alert(1)&lt;/script&gt;") >= 4  # 알림, 편집 칸, 목록
    assert 'name="q" value="&lt;script&gt;"' in page.text


def test_sectors_page_row_buttons_are_outside_bulk_form(
    client: TestClient, themes: dict[str, int]
) -> None:
    """Enter(암묵 제출)는 폼의 첫 제출 단추를 누른다. 줄의 끄기·켜기가 그 자리에 오면 안 된다."""
    page = client.get("/admin/sectors?market=KR&kind=theme").text
    assert '<form method="post" id="group-toggle">' in page
    toggle_form = page.split('id="group-toggle">')[1].split("</form>")[0]
    assert 'name="kind" value="theme"' in toggle_form  # 거른 조건을 함께 보낸다
    bulk = page.split('action="/admin/sectors/bulk">')[1].split("</form>")[0]
    buttons = re.findall(r"<button[^>]*>", bulk)
    owned = [button for button in buttons if 'form="group-toggle"' not in button]
    assert len(buttons) - len(owned) == 2  # 줄마다 하나
    assert all('name="action"' in button for button in owned) and len(owned) == 2
    assert "style=" not in toggle_form


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/admin/sectors?edit={id}"),
        ("post", "/admin/sectors/{id}"),
        ("post", "/admin/sectors/{id}/toggle"),
    ],
)
def test_sector_group_id_beyond_sqlite_integer_is_400(
    client: TestClient, method: str, path: str
) -> None:
    for group_id in ("9" * 20, "-" + "9" * 20):
        response = client.request(method, path.format(id=group_id), headers=ORIGIN)
        assert response.status_code == 400, group_id


# --- 끄기와 켜기 ---


def test_toggle_turns_off_and_on_and_keeps_filter(
    app: FastAPI, client: TestClient, themes: dict[str, int]
) -> None:
    group_id = themes["조선"]
    data = {"q": "조선", "kind": "theme", "state": "on", "ids": [str(themes["조방원"])]}
    response = client.post(f"/admin/sectors/{group_id}/toggle", data=data, headers=ORIGIN)
    query = _query(response)
    assert {key: query[key] for key in ("market", "q", "kind", "state")} == {
        "market": "KR",
        "q": "조선",
        "kind": "theme",
        "state": "on",
    }
    assert query["notice"] == "껐습니다: 조선 · 다음 판정부터 적용됩니다"
    # 체크한 번호가 함께 와도 다른 그룹은 건드리지 않는다
    assert _active(app, group_id, themes["조방원"]) == [False, True]
    page = client.get(response.headers["location"]).text
    assert "껐습니다: 조선" in page and 'value="조선"' in page and "3개 중 0개 표시" in page

    response = client.post(f"/admin/sectors/{group_id}/toggle", headers=ORIGIN)
    assert _query(response) == {
        "market": "KR",
        "notice": "켰습니다: 조선 · 다음 판정부터 적용됩니다",
    }
    assert _active(app, group_id) == [True]


def test_toggle_keeps_stored_judgement(
    app: FastAPI, client: TestClient, themes: dict[str, int], requested: list[str]
) -> None:
    with app.state.session_factory() as session:
        session.add(
            models.LeadingSectorDaily(
                market=Market.KR,
                date=START,
                group_id=themes["조선"],
                rank=1,
                score=100.0,
                status=LeadingStatus.NEW,
                streak_days=1,
            )
        )
        session.commit()
    assert client.post(f"/admin/sectors/{themes['조선']}/toggle", headers=ORIGIN).status_code == 303
    assert _count(app, models.LeadingSectorDaily) == 1
    assert requested == []  # 자동으로 다시 판정하지 않는다


def test_toggle_unknown_group_is_404_and_needs_origin(
    app: FastAPI, client: TestClient, themes: dict[str, int]
) -> None:
    assert client.post("/admin/sectors/99999/toggle", headers=ORIGIN).status_code == 404
    assert client.post("/admin/sectors/abc/toggle", headers=ORIGIN).status_code == 400
    assert client.post(f"/admin/sectors/{themes['조선']}/toggle").status_code == 403
    assert _active(app, themes["조선"]) == [True]


def test_bulk_turns_chosen_groups_off_and_on(
    app: FastAPI, client: TestClient, themes: dict[str, int]
) -> None:
    ids = [str(themes["조선"]), str(themes["조선기자재"])]
    data = {"ids": ids, "action": "off", "market": "KR", "kind": "theme"}
    response = client.post("/admin/sectors/bulk", data=data, headers=ORIGIN)
    query = _query(response)
    assert (query["market"], query["kind"]) == ("KR", "theme")
    assert query["notice"] == "껐습니다: 2개 그룹 · 다음 판정부터 적용됩니다"
    assert _active(app, *themes.values()) == [False, False, True]

    data = {"ids": [*ids, ids[0]], "action": "on", "market": "KR"}  # 두 번 온 번호는 한 번만 센다
    response = client.post("/admin/sectors/bulk", data=data, headers=ORIGIN)
    assert _query(response)["notice"].startswith("켰습니다: 2개 그룹")
    assert _active(app, *themes.values()) == [True, True, True]


@pytest.mark.parametrize(
    ("ids", "action", "expected"),
    [
        (["us"], "off", "국장의 그룹이 아닌 것이 섞여 있습니다"),  # 미장 그룹의 번호를 섞었다
        (["99999"], "off", "국장의 그룹이 아닌 것이 섞여 있습니다"),
        ([], "off", "그룹을 1~500개 고르세요"),
        ([str(number) for number in range(501)], "off", "그룹을 1~500개 고르세요"),
        (["1 OR 1=1"], "off", "그룹 번호가 올바르지 않습니다"),
        (["-1"], "off", "그룹 번호가 올바르지 않습니다"),
        (["kr"], "delete", "끄기와 켜기 가운데 하나를 고르세요"),
        (["kr"], "", "끄기와 켜기 가운데 하나를 고르세요"),
    ],
)
def test_bulk_invalid_request_is_400_and_changes_nothing(
    app: FastAPI,
    client: TestClient,
    themes: dict[str, int],
    ids: list[str],
    action: str,
    expected: str,
) -> None:
    us_id = _group(app, Market.US, "기술").id
    known = {"kr": str(themes["조선"]), "us": str(us_id)}
    sent = [str(themes["조방원"]), *(known.get(group_id, group_id) for group_id in ids)]
    data = {"ids": sent if ids else [], "action": action, "market": "KR", "state": "on"}
    response = client.post("/admin/sectors/bulk", data=data, headers=ORIGIN)
    assert response.status_code == 400
    assert expected in response.text and "아무것도 바꾸지 않았습니다" in response.text
    assert 'value="on" selected' in response.text  # 거른 조건이 남아 있다
    assert _active(app, themes["조선"], themes["조방원"], us_id) == [True, True, True]


def test_bulk_unknown_market_is_400_and_needs_origin(
    app: FastAPI, client: TestClient, themes: dict[str, int]
) -> None:
    data = {"ids": [str(themes["조선"])], "action": "off", "market": "JP"}
    assert client.post("/admin/sectors/bulk", data=data, headers=ORIGIN).status_code == 400
    data["market"] = "KR"
    assert client.post("/admin/sectors/bulk", data=data).status_code == 403
    assert _active(app, themes["조선"]) == [True]


# --- 사용자 정의 그룹 만들기 ---


def _create(client: TestClient, market: str, name: str, codes: str) -> object:
    data = {"market": market, "name": name, "codes": codes}
    return client.post("/admin/sectors", data=data, headers=ORIGIN)


def test_create_group_with_existing_symbols(
    app: FastAPI, client: TestClient, requested: list[str]
) -> None:
    symbols = _count(app, models.Symbol)
    response = _create(client, "US", " 빅테크 ", "aapl, MSFT\nnvda,AAPL\r\n")
    query = _query(response)
    assert query["market"] == "US"
    assert query["notice"] == (
        "만들었습니다: 빅테크 3종목 · 새 종목의 일봉과 그룹 값은 다음 정기 수집에서 채웁니다"
        " · 지난 판정에 반영하려면 기준 화면에서 다시 계산하세요"
    )
    group = _group(app, Market.US, "빅테크")
    assert (group.kind, group.is_active, group.etf_symbol_id) == ("custom", True, None)
    assert _members(app, group.id) == {"AAPL", "MSFT", "NVDA"}
    assert _count(app, models.Symbol) == symbols
    assert requested == []  # 수집을 바로 걸지 않는다
    page = client.get(response.headers["location"]).text
    assert "빅테크" in page and "종목 편집" in page and "26개 중 26개 표시" in page


def test_create_group_adds_unknown_symbol_as_non_watch_stock(
    app: FastAPI, client: TestClient, companies: dict[str, FakeCompanyAdapter]
) -> None:
    _add_group(app, Market.KR, SectorGroupKind.THEME, "조선", ("000101",))
    assert _create(client, "KR", "반도체 묶음", "000101, 005930").status_code == 303
    symbol = _symbol(app, Market.KR, "005930")
    assert (symbol.name, symbol.kind, symbol.currency) == ("삼성전자", SymbolKind.STOCK, "KRW")
    assert (symbol.is_watch, symbol.is_active, symbol.dart_corp_code) == (False, True, None)
    assert companies["dart"].asked == ["005930"]  # 있는 종목은 찾지 않는다
    assert _members(app, _group(app, Market.KR, "반도체 묶음").id) == {"000101", "005930"}
    assert "삼성전자" not in client.get("/").text  # 관심종목이 아니다


def test_create_group_with_unfound_code_saves_nothing(
    app: FastAPI, client: TestClient, companies: dict[str, FakeCompanyAdapter]
) -> None:
    symbols = _count(app, models.Symbol)
    response = _create(client, "US", "묶음", "AAPL, IBM, ZZZZ, QQQ")
    assert response.status_code == 400
    assert "종목을 찾지 못했습니다: ZZZZ, QQQ" in response.text
    assert "관심종목으로 먼저 등록" in response.text
    assert 'value="묶음"' in response.text and "AAPL, IBM, ZZZZ, QQQ" in response.text
    # 찾은 종목(IBM)도 넣지 않는다
    assert _group(app, Market.US, "묶음") is None and _count(app, models.Symbol) == symbols


@pytest.mark.parametrize(
    ("market", "name", "codes", "expected"),
    [
        ("US", "", "AAPL", "그룹 이름은 1~50자"),
        ("US", "가" * 51, "AAPL", "그룹 이름은 1~50자"),
        ("US", "기술", "AAPL", "같은 이름의 그룹이 이미 있습니다: 기술"),  # 종류가 달라도 겹친다
        ("US", "묶음", " , \n", "종목은 1~30개입니다 (받은 것 0개)"),
        ("US", "묶음", ",".join(f"A{n}" for n in range(31)), "종목은 1~30개입니다 (받은 것 31개)"),
        ("US", "묶음", "AAPL, MS FT", "미장 코드는"),
        ("KR", "묶음", "00593", "국장 코드는 영숫자 6자리"),
        ("US", "묶음", "AAPL, SPX", "지수는 구성 종목으로 넣을 수 없습니다: SPX"),
        ("US", "묶음", "A" * 501, "종목 코드 입력은 500자까지"),
        ("JP", "묶음", "AAPL", "시장을 고르세요"),
    ],
)
def test_create_group_invalid_input_is_400(
    app: FastAPI, client: TestClient, market: str, name: str, codes: str, expected: str
) -> None:
    groups = _count(app, models.SectorGroup)
    response = _create(client, market, name, codes)
    assert response.status_code == 400 and expected in response.text
    assert _count(app, models.SectorGroup) == groups


def test_create_group_same_name_in_other_market_is_allowed(
    app: FastAPI, client: TestClient
) -> None:
    _add_group(app, Market.KR, SectorGroupKind.THEME, "조선", ("000101",))
    assert _create(client, "KR", "기술", "000101").status_code == 303  # 미장에 `기술`이 있다
    assert _group(app, Market.KR, "기술").kind == "custom"


def test_create_group_thirty_codes_is_allowed(app: FastAPI, client: TestClient) -> None:
    codes = tuple(f"A{number}" for number in range(30))
    _add_group(app, Market.US, SectorGroupKind.CUSTOM, "재료", codes)
    assert _create(client, "US", "서른", ", ".join(codes)).status_code == 303
    assert len(_members(app, _group(app, Market.US, "서른").id)) == 30


@pytest.mark.parametrize("job", ["collect_us", "rejudge_us"])
def test_create_group_while_market_job_runs_is_400(
    app: FastAPI, client: TestClient, job: str
) -> None:
    with _running(app, job):
        response = _create(client, "US", "묶음", "AAPL")
        assert response.status_code == 400 and BUSY in response.text
        assert 'value="묶음"' in response.text
    assert _group(app, Market.US, "묶음") is None
    with _running(app, "collect_kr"):  # 다른 시장의 수집은 막지 않는다
        assert _create(client, "US", "묶음", "AAPL").status_code == 303


def _made_meanwhile(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, adapter: FakeCompanyAdapter
) -> None:
    """기업을 찾는 사이에 다른 곳(수집)이 같은 종목을 만든 상황을 만든다."""
    find = adapter.company

    def company(market: Market, code: str) -> Company | None:
        currency = "KRW" if market == Market.KR else "USD"
        with app.state.session_factory() as session:
            session.add(
                models.Symbol(market=market, code=code, name=code, kind="stock", currency=currency)
            )
            session.commit()
        return find(market, code)

    monkeypatch.setattr(adapter, "company", company)


def test_create_group_symbol_made_meanwhile_is_400_to_retry(
    app: FastAPI,
    client: TestClient,
    companies: dict[str, FakeCompanyAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _made_meanwhile(app, monkeypatch, companies["edgar"])
    response = _create(client, "US", "묶음", "AAPL, IBM")
    assert response.status_code == 400 and "다시 시도하세요" in response.text
    assert 'value="묶음"' in response.text and "AAPL, IBM" in response.text
    assert _group(app, Market.US, "묶음") is None  # 그룹도 되돌린다
    # 다시 보내면 이제 있는 종목이라 저장된다
    assert _create(client, "US", "묶음", "AAPL, IBM").status_code == 303
    assert _members(app, _group(app, Market.US, "묶음").id) == {"AAPL", "IBM"}


def test_save_group_symbol_made_meanwhile_is_400_to_retry(
    app: FastAPI,
    client: TestClient,
    themes: dict[str, int],
    companies: dict[str, FakeCompanyAdapter],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    group_id = themes["조방원"]
    _add_values(app, group_id)
    _made_meanwhile(app, monkeypatch, companies["dart"])
    response = _save(client, group_id, name="새 이름", codes="000101, 005930")
    assert response.status_code == 400 and "다시 시도하세요" in response.text
    assert 'value="새 이름"' in response.text  # 넣은 값이 남아 있다
    assert _group(app, Market.KR, "조방원").id == group_id  # 이름도 되돌린다
    assert _members(app, group_id) == {"000101", "000201"}
    assert _value_counts(app, group_id) == (2, 2)


def test_group_members_reject_inactive_symbol(
    app: FastAPI, client: TestClient, themes: dict[str, int]
) -> None:
    with app.state.session_factory() as session:
        symbol = session.scalar(select(models.Symbol).where(models.Symbol.code == "000102"))
        symbol.is_active = False
        session.commit()
    expected = "꺼진 종목은 구성 종목으로 넣을 수 없습니다: 000102"
    response = _create(client, "KR", "묶음", "000101, 000102")
    assert response.status_code == 400 and expected in response.text
    assert _group(app, Market.KR, "묶음") is None
    response = _save(client, themes["조방원"], name="조방원", codes="000101, 000102")
    assert response.status_code == 400 and expected in response.text
    assert _members(app, themes["조방원"]) == {"000101", "000201"}


def test_create_group_without_origin_is_403(app: FastAPI, client: TestClient) -> None:
    data = {"market": "US", "name": "묶음", "codes": "AAPL"}
    assert client.post("/admin/sectors", data=data).status_code == 403
    assert _group(app, Market.US, "묶음") is None


# --- 편집 ---


def _save(client: TestClient, group_id: int, **data: str) -> object:
    return client.post(f"/admin/sectors/{group_id}", data=data, headers=ORIGIN)


def test_edit_page_shows_members_and_last_bar_dates(app: FastAPI, client: TestClient) -> None:
    group = _group(app, Market.US, "기술")
    with app.state.session_factory() as session:
        session.add(
            models.PriceDaily(
                symbol_id=_symbol(app, Market.US, "AAPL").id,
                date=dt.date(2026, 12, 30),
                open=1,
                high=1,
                low=1,
                close=1,
                volume=1,
            )
        )
        session.commit()
    # 주소의 시장이 달라도 그 그룹의 시장을 보여 준다
    page = client.get(f"/admin/sectors?market=KR&edit={group.id}&kind=etf")
    assert page.status_code == 200
    assert "주도주 후보 편집" in page.text and "AAPL, AVGO, MSFT, NVDA" in page.text
    assert "<td>26/12/30</td>" in page.text and page.text.count("일봉 없음") == 3
    assert 'name="name"' not in page.text.split('id="group-list"')[0]  # 이름 칸이 없다
    assert 'name="kind" value="etf"' in page.text  # 저장 뒤에 돌아갈 조건
    assert "25개 중 25개 표시" in page.text


def test_edit_page_of_custom_group_has_name_field(
    client: TestClient, themes: dict[str, int]
) -> None:
    page = client.get(f"/admin/sectors?edit={themes['조방원']}").text
    assert "종목 편집" in page and 'name="name" value="조방원"' in page
    assert "000101, 000201" in page


def test_edit_theme_or_unknown_group_is_404(client: TestClient, themes: dict[str, int]) -> None:
    assert client.get(f"/admin/sectors?edit={themes['조선']}").status_code == 404
    assert client.get("/admin/sectors?edit=99999").status_code == 404
    assert _save(client, themes["조선"], name="조선", codes="000101").status_code == 404
    assert _save(client, 99999, name="조선", codes="000101").status_code == 404


def test_save_custom_members_deletes_its_values_only(
    app: FastAPI, client: TestClient, themes: dict[str, int], requested: list[str]
) -> None:
    group_id, other_id = themes["조방원"], themes["조선"]
    _add_values(app, group_id)
    _add_values(app, other_id)
    response = _save(client, group_id, name="조방원", codes="000201, 000102", q="조", state="on")
    query = _query(response)
    assert (query["market"], query["q"], query["state"]) == ("KR", "조", "on")
    assert query["notice"].startswith("저장했습니다: 조방원 2종목 · 새 종목의 일봉과 그룹 값은")
    assert "기준 화면에서 다시 계산하세요" in query["notice"]
    assert _members(app, group_id) == {"000201", "000102"}
    assert _value_counts(app, group_id) == (0, 0)
    assert _value_counts(app, other_id) == (2, 2)
    assert requested == []


def test_save_etf_candidates_keeps_its_values(
    app: FastAPI, client: TestClient, companies: dict[str, FakeCompanyAdapter]
) -> None:
    group_id = _group(app, Market.US, "기술").id
    _add_values(app, group_id)
    response = _save(client, group_id, codes="AAPL, MSFT, IBM")
    # 그룹 값은 ETF 일봉에서 나오므로 "그룹 값을 채운다"고 알리지 않는다
    assert _query(response)["notice"] == (
        "저장했습니다: 기술 3종목 · 새 종목의 일봉은 다음 정기 수집에서 받습니다"
        " · 지난 판정에 반영하려면 기준 화면에서 다시 계산하세요"
    )
    assert _members(app, group_id) == {"AAPL", "MSFT", "IBM"}
    assert _value_counts(app, group_id) == (2, 2)  # 값은 ETF 일봉에서 나온다
    assert _symbol(app, Market.US, "IBM").is_watch is False
    assert _group(app, Market.US, "기술").name == "기술"


def test_save_etf_group_with_other_name_is_400(app: FastAPI, client: TestClient) -> None:
    group_id = _group(app, Market.US, "기술").id
    response = _save(client, group_id, name="빅테크", codes="AAPL")
    assert response.status_code == 400
    assert "대표 ETF 그룹의 이름은 고칠 수 없습니다" in response.text
    assert _group(app, Market.US, "기술").id == group_id
    assert _members(app, group_id) == {"AAPL", "MSFT", "NVDA", "AVGO"}


def test_save_name_only_keeps_values_even_while_collecting(
    app: FastAPI, client: TestClient, themes: dict[str, int]
) -> None:
    group_id = themes["조방원"]
    _add_values(app, group_id)
    with _running(app, "collect_kr"):
        response = _save(client, group_id, name="조선·방산·원전", codes="000201,000101")
    assert _query(response)["notice"] == "저장했습니다: 조선·방산·원전"
    assert _group(app, Market.KR, "조선·방산·원전").id == group_id
    assert _value_counts(app, group_id) == (2, 2)
    assert _members(app, group_id) == {"000101", "000201"}

    response = _save(client, group_id, name="조선·방산·원전", codes="000101, 000201")
    assert _query(response)["notice"] == "바뀐 것이 없습니다: 조선·방산·원전"


@pytest.mark.parametrize("job", ["collect_kr", "rejudge_kr"])
def test_save_members_while_market_job_runs_is_400(
    app: FastAPI, client: TestClient, themes: dict[str, int], job: str
) -> None:
    group_id = themes["조방원"]
    _add_values(app, group_id)
    with _running(app, job):
        response = _save(client, group_id, name="새 이름", codes="000101")
    assert response.status_code == 400 and BUSY in response.text
    assert 'value="새 이름"' in response.text  # 넣은 값이 남아 있다
    assert _group(app, Market.KR, "조방원").id == group_id  # 이름도 저장하지 않는다
    assert _members(app, group_id) == {"000101", "000201"}
    assert _value_counts(app, group_id) == (2, 2)


@pytest.mark.parametrize(
    ("name", "codes", "expected"),
    [
        ("조선", "000101", "같은 이름의 그룹이 이미 있습니다: 조선"),
        ("", "000101", "그룹 이름은 1~50자"),
        ("가" * 51, "000101", "그룹 이름은 1~50자"),
        ("조방원", "", "종목은 1~30개입니다 (받은 것 0개)"),
        ("조방원", "000101, 999999", "종목을 찾지 못했습니다: 999999"),
        ("조방원", "000101, <b>", "국장 코드는 영숫자 6자리"),
    ],
)
def test_save_group_invalid_input_is_400_and_saves_nothing(
    app: FastAPI,
    client: TestClient,
    themes: dict[str, int],
    companies: dict[str, FakeCompanyAdapter],
    name: str,
    codes: str,
    expected: str,
) -> None:
    group_id = themes["조방원"]
    _add_values(app, group_id)
    response = _save(client, group_id, name=name, codes=codes)
    assert response.status_code == 400 and expected in response.text
    assert "<b>" not in response.text.split('id="edit-group"')[1].split("</form>")[0]
    assert _group(app, Market.KR, "조방원").id == group_id
    assert _members(app, group_id) == {"000101", "000201"}
    assert _value_counts(app, group_id) == (2, 2)


def test_save_group_without_origin_is_403(
    app: FastAPI, client: TestClient, themes: dict[str, int]
) -> None:
    data = {"name": "조방원", "codes": "000101"}
    assert client.post(f"/admin/sectors/{themes['조방원']}", data=data).status_code == 403
    assert _members(app, themes["조방원"]) == {"000101", "000201"}


def test_changed_custom_group_is_computed_from_the_start_by_next_collect(
    app: FastAPI, client: TestClient
) -> None:
    """구성을 바꿔 값이 지워진 그룹은 다음 섹터 수집이 처음 날짜부터 다시 계산한다."""
    group_id = _add_group(app, Market.US, SectorGroupKind.CUSTOM, "묶음", ("UP", "FLAT"))
    closes = {"SPX": [100.0, 101.0, 102.0, 103.0], "UP": [10.0, 11.0, 12.1, 13.31]}
    closes["FLAT"] = [10.0] * 4
    with app.state.session_factory() as session:
        for code, values in closes.items():
            symbol_id = session.scalar(select(models.Symbol.id).where(models.Symbol.code == code))
            for offset, close in enumerate(values):
                session.add(
                    models.PriceDaily(
                        symbol_id=symbol_id,
                        date=START + dt.timedelta(days=offset),
                        open=close,
                        high=close,
                        low=close,
                        close=close,
                        volume=1,
                    )
                )
        session.commit()
    context = JobContext(config=app.state.config, session_factory=app.state.session_factory)
    now = dt.datetime(2026, 12, 26, 3, 0, tzinfo=dt.UTC)

    def daily() -> list[tuple[dt.date, float]]:
        with app.state.session_factory() as session:
            rows = session.execute(
                select(models.SectorDaily.date, models.SectorDaily.change_pct)
                .where(models.SectorDaily.group_id == group_id)
                .order_by(models.SectorDaily.date)
            )
            return [(day, round(change, 2)) for day, change in rows]

    sectors.collect(context, Market.US, now)
    days = [START + dt.timedelta(days=offset) for offset in (1, 2, 3)]
    assert daily() == [(day, 5.0) for day in days]  # 두 종목(+10%, 0%)의 평균

    assert _save(client, group_id, name="묶음", codes="UP").status_code == 303
    assert daily() == []
    sectors.collect(context, Market.US, now)
    assert daily() == [(day, 10.0) for day in days]  # 마지막 날만이 아니라 처음부터다
