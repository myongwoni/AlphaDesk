"""관심종목 화면의 뉴스 별칭 입력."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from alpha_desk import settings
from alpha_desk.models import Symbol

ORIGIN = {"Origin": "http://127.0.0.1:8000"}


@pytest.fixture(autouse=True)
def no_collect(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """등록할 때 실행되는 수집을 막고, 요청된 작업 이름을 모은다."""
    requested: list[str] = []
    monkeypatch.setattr(
        app.state.scheduler, "run_now", lambda job, **_options: requested.append(job)
    )
    return requested


def _register(client: TestClient, market: str, code: str, name: str, kind: str = "stock") -> int:
    data = {"market": market, "code": code, "name": name, "kind": kind}
    assert client.post("/admin/watchlist", data=data, headers=ORIGIN).status_code == 303
    return _symbol_id(client.app, code)  # type: ignore[arg-type]


def _symbol_id(app: FastAPI, code: str) -> int:
    with app.state.session_factory() as session:
        return session.scalars(select(Symbol.id).where(Symbol.code == code)).one()


def _save(client: TestClient, symbol_id: int, aliases: str) -> object:
    path = f"/admin/watchlist/{symbol_id}/aliases"
    return client.post(path, data={"aliases": aliases}, headers=ORIGIN)


def _aliases(app: FastAPI) -> dict[str, list[str]]:
    with app.state.session_factory() as session:
        return settings.get(session, "news.aliases")


def test_watchlist_shows_alias_column_for_stock_only(client: TestClient) -> None:
    stock = _register(client, "KR", "005380", "현대자동차")
    etf = _register(client, "KR", "069500", "KODEX 200", "etf")
    page = client.get("/admin/watchlist").text
    assert "<th>뉴스 별칭</th>" in page
    assert f"/admin/watchlist/{stock}/aliases" in page
    assert 'name="aliases" value="" placeholder="-"' in page
    assert f"/admin/watchlist/{etf}/aliases" not in page  # ETF는 `-`다
    assert '<td class="flat">-</td>' in page


def test_save_aliases_cleans_input_and_keeps_other_symbols(
    app: FastAPI, client: TestClient, no_collect: list[str]
) -> None:
    kr = _register(client, "KR", "005380", "현대자동차")
    us = _register(client, "US", "GOOGL", "Alphabet Inc.")
    assert _save(client, us, "Google").status_code == 303
    no_collect.clear()
    # 앞뒤 공백을 떼고, 빈 항목과 대소문자만 다른 중복은 버린다(먼저 적은 것이 남는다)
    response = _save(client, kr, " 현대차 ,, Hyundai Motor,현대차, hyundai motor , ")
    assert response.status_code == 303
    page = client.get(response.headers["location"]).text
    assert "뉴스 별칭을 저장했습니다(현대차, Hyundai Motor): 현대자동차 (005380)" in page
    assert 'name="aliases" value="현대차, Hyundai Motor"' in page
    assert 'name="aliases" value="Google"' in page
    assert _aliases(app) == {"US:GOOGL": ["Google"], "KR:005380": ["현대차", "Hyundai Motor"]}
    assert no_collect == []  # 저장해도 수집을 바로 돌리지 않는다


def test_save_aliases_empty_removes_only_that_symbol(app: FastAPI, client: TestClient) -> None:
    kr = _register(client, "KR", "005380", "현대자동차")
    us = _register(client, "US", "GOOGL", "Alphabet Inc.")
    _save(client, kr, "현대차")
    _save(client, us, "Google")
    response = _save(client, kr, " , ")
    assert response.status_code == 303
    assert "뉴스 별칭을 지웠습니다" in client.get(response.headers["location"]).text
    assert _aliases(app) == {"US:GOOGL": ["Google"]}
    assert _save(client, kr, "").status_code == 303  # 없는 항목을 지워도 된다
    assert _aliases(app) == {"US:GOOGL": ["Google"]}


@pytest.mark.parametrize(
    ("entered", "expected"),
    [
        ("현대차, A", "별칭은 2~40자입니다"),
        ("가" * 41, "별칭은 2~40자입니다"),
        (", ".join(f"별칭{number}" for number in range(11)), "별칭은 종목당 10개까지입니다"),
    ],
)
def test_save_aliases_over_limit_is_400_and_not_saved(
    app: FastAPI, client: TestClient, entered: str, expected: str
) -> None:
    symbol_id = _register(client, "KR", "005380", "현대자동차")
    _save(client, symbol_id, "현대차")
    with app.state.session_factory() as session:
        session.get(Symbol, symbol_id).dart_corp_code = "00164742"
        session.commit()
    response = _save(client, symbol_id, entered)
    assert response.status_code == 400
    assert f"뉴스 별칭: {expected}: 현대자동차 (005380)" in response.text
    assert f'name="aliases" value="{entered}"' in response.text  # 넣은 값은 남는다
    assert 'name="identifier" value="00164742"' in response.text  # 다른 칸은 그대로다
    assert _aliases(app) == {"KR:005380": ["현대차"]}


def test_save_aliases_too_long_input_is_rejected_before_split(
    app: FastAPI, client: TestClient
) -> None:
    symbol_id = _register(client, "KR", "005380", "현대자동차")
    # 나누면 `현대차` 하나뿐이지만 입력 전체가 500자를 넘는다
    response = _save(client, symbol_id, "현대차" + "," * 600)
    assert response.status_code == 400
    assert "뉴스 별칭: 별칭 입력은 500자까지입니다: 현대자동차 (005380)" in response.text
    # 되돌려 주는 입력값도 500자에서 자른다
    assert f'name="aliases" value="현대차{"," * 497}"' in response.text
    assert "," * 498 not in response.text
    assert _aliases(app) == {}

    assert _save(client, symbol_id, "현대차" + "," * 497).status_code == 303  # 500자는 받는다
    assert _aliases(app) == {"KR:005380": ["현대차"]}


def test_save_aliases_at_limit_is_saved(app: FastAPI, client: TestClient) -> None:
    symbol_id = _register(client, "KR", "005380", "현대자동차")
    entered = ["가" * 40, "나다", *(f"별칭{number}" for number in range(8))]
    assert _save(client, symbol_id, ",".join(entered)).status_code == 303
    assert _aliases(app) == {"KR:005380": entered}


def test_save_aliases_etf_index_unknown_or_non_watch_is_404(
    app: FastAPI, client: TestClient
) -> None:
    _register(client, "KR", "069500", "KODEX 200", "etf")
    with app.state.session_factory() as session:
        kospi = session.scalars(select(Symbol).where(Symbol.code == "KOSPI")).one()
        kospi.is_watch = True  # 관심 표시가 켜져 있어도 지수는 받지 않는다
        session.add(Symbol(market="KR", code="000660", name="비관심", kind="stock", currency="KRW"))
        session.commit()
    for code in ("069500", "KOSPI", "000660"):
        assert _save(client, _symbol_id(app, code), "별칭").status_code == 404
    assert _save(client, 9999, "별칭").status_code == 404
    assert _aliases(app) == {}


def test_save_aliases_without_origin_is_403(app: FastAPI, client: TestClient) -> None:
    symbol_id = _register(client, "KR", "005380", "현대자동차")
    path = f"/admin/watchlist/{symbol_id}/aliases"
    assert client.post(path, data={"aliases": "현대차"}).status_code == 403
    assert _aliases(app) == {}


def test_aliases_are_escaped_on_page(app: FastAPI, client: TestClient) -> None:
    symbol_id = _register(client, "US", "GOOGL", "Alphabet Inc.")
    entered = '"><script>alert(1)</script>'
    response = _save(client, symbol_id, entered)
    assert response.status_code == 303
    page = client.get(response.headers["location"]).text  # 알림과 입력 칸 양쪽에 나온다
    assert "<script>alert(1)" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert _aliases(app) == {"US:GOOGL": [entered]}
    rejected = _save(client, symbol_id, "<b>x</b>, y")  # 저장하지 않은 값도 이스케이프된다
    assert rejected.status_code == 400
    assert "<b>x</b>" not in rejected.text and "&lt;b&gt;x&lt;/b&gt;" in rejected.text
