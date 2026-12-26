import datetime as dt
import re

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from alpha_desk import queries, web
from alpha_desk.config import Config
from alpha_desk.domain import Market, SymbolKind
from alpha_desk.models import InvestorFlowDaily, PriceDaily, Symbol
from alpha_desk.web.app import create_app

DAY = dt.date(2026, 12, 24)  # 목요일
EOK = 100_000_000


def _add_symbol(
    app: FastAPI,
    market: Market,
    code: str,
    name: str,
    kind: SymbolKind = SymbolKind.STOCK,
    **flags: bool,
) -> None:
    values = {"is_watch": True, "is_active": True, **flags}
    currency = "KRW" if market == Market.KR else "USD"
    with app.state.session_factory() as session:
        session.add(
            Symbol(
                market=market,
                code=code,
                name=name,
                kind=kind,
                currency=currency,
                **values,
            )
        )
        session.commit()


def _symbol_id(app: FastAPI, code: str) -> int:
    with app.state.session_factory() as session:
        return session.scalars(select(Symbol.id).where(Symbol.code == code)).one()


def _add_bars(app: FastAPI, code: str, bars: list[tuple[float, int]]) -> None:
    """`(종가, 거래량)`을 날짜 오름차순으로 넣는다. 마지막 봉의 날짜가 `DAY`다."""
    with app.state.session_factory() as session:
        symbol_id = session.scalars(select(Symbol.id).where(Symbol.code == code)).one()
        for offset, (close, volume) in enumerate(reversed(bars)):
            session.add(
                PriceDaily(
                    symbol_id=symbol_id,
                    date=DAY - dt.timedelta(days=offset),
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    volume=volume,
                )
            )
        session.commit()


def _add_flow(app: FastAPI, code: str, date: dt.date, foreign: int, institution: int) -> None:
    with app.state.session_factory() as session:
        symbol_id = session.scalars(select(Symbol.id).where(Symbol.code == code)).one()
        session.add(
            InvestorFlowDaily(
                symbol_id=symbol_id,
                date=date,
                foreign_net=foreign,
                institution_net=institution,
                individual_net=0,
            )
        )
        session.commit()


def _cells(page: str, name: str) -> list[str]:
    """관심종목 표에서 그 종목 줄의 숫자 칸 글자를 순서대로 돌려준다."""
    row = re.search(rf"<tr>\s*<td[^>]*><a[^>]*>{name}</a>.*?</tr>", page, re.DOTALL)
    assert row is not None, f"{name} 줄이 없습니다"
    return re.findall(r'<td class="num[^>]*>([^<]*)</td>', row.group(0))


def test_dashboard_empty_shows_guide(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "관심종목이 없습니다" in response.text
    assert "/admin/watchlist" in response.text
    assert "수집 정상" in response.text
    assert "/symbols/KR/KOSPI" not in response.text  # 지수는 관심종목이 아니다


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


def test_dashboard_index_shows_value_change_and_date(app: FastAPI, client: TestClient) -> None:
    _add_bars(app, "KOSPI", [(2821.98, 0), (2845.12, 0)])
    page = client.get("/").text
    assert "KOSPI" in page and "KOSDAQ" in page
    assert '<div class="value">2,845.12</div>' in page
    assert '<div class="chg up">▲ 23.14 (+0.82%)</div>' in page
    assert '<div class="meta">2026-12-24 (목)</div>' in page
    assert "기준일 2026-12-24 (목)" in page
    # 일봉이 없는 KOSDAQ은 값이 없다
    assert '<div class="value">-</div>' in page and '<div class="chg flat">-</div>' in page
    assert "키움 키가 설정되지 않았습니다" not in page  # 일봉이 있으면 빈 상태가 아니다


def test_dashboard_table_shows_figures(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    # 이전 20거래일의 평균 거래량은 1,000이고 최신 거래량은 2,300이다
    _add_bars(app, "000010", [(400000, 1000)] * 20 + [(412500, 2300)])
    _add_flow(app, "000010", DAY - dt.timedelta(days=1), -999 * EOK, 999 * EOK)
    _add_flow(app, "000010", DAY, 3210 * EOK, -40 * EOK)
    page = client.get("/").text
    assert _cells(page, "예시조선") == ["412,500", "+3.13%", "2.3배", "+3,210", "-40", "-", "-"]
    assert 'href="/symbols/KR/000010"' in page
    # 3.125%는 사사오입으로 3.13%다
    assert '<td class="num up" data-sort="3.125">+3.13%</td>' in page
    assert '<td class="num down" data-sort="-4000000000">-40</td>' in page
    assert "기준일 2026-12-24 (목)" in page  # 지수 일봉이 없으면 관심종목의 날짜를 쓴다


def test_dashboard_table_without_enough_bars_shows_dash(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "일봉없음")
    _add_symbol(app, Market.KR, "000020", "봉하나")
    _add_symbol(app, Market.KR, "000030", "봉스물")
    _add_bars(app, "000020", [(71200, 500)])
    _add_bars(app, "000030", [(100, 1000)] * 19 + [(99, 3000)])
    page = client.get("/").text
    assert _cells(page, "일봉없음") == ["-"] * 7
    assert _cells(page, "봉하나") == ["71,200", "-", "-", "-", "-", "-", "-"]
    # 이전 봉이 19개뿐이면 등락률만 나온다
    assert _cells(page, "봉스물") == ["99", "-1.00%", "-", "-", "-", "-", "-"]


def test_dashboard_table_uses_21st_bar_and_previous_20_average(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "봉스물셋")
    # 최신 봉에서 21번째 봉(종가 250)이 20일 수익률의 기준이고, 그보다 오래된 두 봉은 쓰지 않는다
    bars = [(1, 1_000_000)] * 2 + [(250, 1000)] + [(400, 1000)] * 19 + [(500, 3000)]
    _add_bars(app, "000010", bars)
    assert _cells(client.get("/").text, "봉스물셋")[:3] == ["500", "+25.00%", "3.0배"]
    page = client.get("/symbols/KR/000010").text
    assert "<b>3.0배</b>" in page and '<b class="up">+100.00%</b>' in page


def test_dashboard_table_zero_volume_and_zero_close_show_dash(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "거래없음")
    # 이전 20거래일의 평균 거래량이 0이고 직전 종가와 20거래일 전 종가가 0이다
    _add_bars(app, "000010", [(0, 0)] * 20 + [(100, 500)])
    assert _cells(client.get("/").text, "거래없음")[:3] == ["100", "-", "-"]
    page = client.get("/symbols/KR/000010").text
    assert '<div class="chg flat">-</div>' in page
    assert page.count("<b>-</b>") == 4  # PER, PBR, ROE, 거래량 배수
    assert '<b class="flat">-</b>' in page


def test_dashboard_flows_use_only_latest_bar_date(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "어제수급")
    _add_bars(app, "000010", [(100, 10), (101, 10)])
    _add_flow(app, "000010", DAY - dt.timedelta(days=1), 3210 * EOK, -40 * EOK)
    _add_symbol(app, Market.KR, "000020", "내일수급")
    _add_bars(app, "000020", [(100, 10), (101, 10)])
    _add_flow(app, "000020", DAY, 7 * EOK, -8 * EOK)
    _add_flow(app, "000020", DAY + dt.timedelta(days=1), 999 * EOK, 999 * EOK)
    page = client.get("/").text
    # 최신 일봉 날짜의 수급이 없으면 다른 날의 값을 쓰지 않는다
    assert _cells(page, "어제수급")[3:5] == ["-", "-"]
    # 수급이 일봉보다 앞서 있어도 일봉 날짜의 행을 쓴다
    assert _cells(page, "내일수급")[3:5] == ["+7", "-8"]


def test_dashboard_color_follows_rounded_text(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "미세변동")
    _add_bars(app, "000010", [(1_000_000, 10), (1_000_040, 10)])  # +0.004%
    _add_flow(app, "000010", DAY, 40_000_000, -150_000_000)
    page = client.get("/").text
    assert _cells(page, "미세변동")[1] == "0.00%"
    assert re.search(r'<td class="num flat" data-sort="0\.00[0-9e.\-]*">0\.00%</td>', page)
    assert '<td class="num flat" data-sort="40000000">0</td>' in page
    assert '<td class="num down" data-sort="-150000000">-2</td>' in page  # 사사오입


def test_dashboard_table_sorts_by_change_desc(app: FastAPI, client: TestClient) -> None:
    for code, name, closes in [
        ("000010", "하락", [100, 95]),
        ("000020", "값없음", [100]),
        ("000030", "상승", [100, 107]),
        ("000040", "보합", [100, 100]),
    ]:
        _add_symbol(app, Market.KR, code, name)
        _add_bars(app, code, [(close, 10) for close in closes])
    page = client.get("/").text
    order = [page.index(f">{name}</a>") for name in ["상승", "보합", "하락", "값없음"]]
    assert order == sorted(order)
    assert _cells(page, "보합")[1] == "0.00%"


def test_dashboard_us_shows_dollar_price_without_flows(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.US, "AAPL", "Apple")
    _add_bars(app, "AAPL", [(250.0, 100), (1255.5, 100)])
    page = client.get("/?market=US").text
    assert _cells(page, "Apple") == ["1,255.50", "+402.20%", "-", "-", "-"]
    assert "S&amp;P 500" in page and "나스닥" in page and "다우" in page
    assert "KOSPI" not in page


def test_dashboard_without_kiwoom_key_and_bars_shows_guide(client: TestClient) -> None:
    page = client.get("/").text
    assert "키움 키가 설정되지 않았습니다" in page
    assert "KIWOOM_APP_KEY" in page and "KIWOOM_SECRET_KEY" in page
    assert "기준일" not in page


def test_dashboard_with_kiwoom_key_hides_guide(config: Config) -> None:
    keyed = config.model_copy(update={"kiwoom_app_key": "app-key", "kiwoom_secret_key": "secret"})
    with TestClient(create_app(keyed, run_scheduler=False)) as client:
        page = client.get("/").text
    assert "키움 키가 설정되지 않았습니다" not in page
    assert "app-key" not in page and "secret" not in page


def test_symbol_page_shows_summary_and_chart(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    # 20거래일 전 종가는 312,500이고 이전 20거래일의 평균 거래량은 1,000이다
    _add_bars(app, "000010", [(312500, 1000)] + [(400000, 1000)] * 19 + [(412500, 2300)])
    _add_flow(app, "000010", DAY, 3210 * EOK, -40 * EOK)
    response = client.get("/symbols/KR/000010")
    assert response.status_code == 200
    page = response.text
    assert "<h1>예시조선 <small>000010 · 국장</small></h1>" in page
    assert "관심종목" in page and "기준일 2026-12-24 (목)" in page
    assert '<div class="value">412,500</div>' in page
    assert '<div class="chg up">▲ 12,500 (+3.13%)</div>' in page
    assert "<span>거래량</span><b>2,300</b>" in page and "<b>2.3배</b>" in page
    assert '<b class="up">+32.00%</b>' in page
    assert page.count("<b>-</b>") == 3  # PER, PBR, ROE
    symbol_id = _symbol_id(app, "000010")
    assert f'data-src="/api/symbols/{symbol_id}/bars" data-precision="0"' in page
    assert f'data-src="/api/symbols/{symbol_id}/flows"' in page
    # 일별 순매수 막대 차트의 자리는 계열마다 하나다
    assert "일별 순매수 (억 원)" in page
    # 막대 차트는 기본이 접힌 `<details>` 안에 있다(open 속성 없음)
    assert '<details id="flow-bars">' in page
    folded = page.split('<details id="flow-bars">')[1].split("</details>")[0]
    assert "<summary" in folded
    for key in ("foreign_net", "institution_net", "individual_net"):
        assert page.count(f'data-flow="{key}"') == 1 and f'data-flow="{key}"' in folded
    assert "3개월" in page and "1년" in page and "5년" in page
    assert "실적" not in page and "공시" not in page and "뉴스" not in page


def test_symbol_page_loads_chart_library_with_integrity(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    _add_bars(app, "000010", [(412500, 2300)])
    page = client.get("/symbols/KR/000010").text
    assert "lightweight-charts@5.4.0/dist/lightweight-charts.standalone.production.js" in page
    assert (
        'integrity="sha384-oqMcaI4Wk8y8LxBb5ZeIshGgv++WObZxJFlX2Q4YR6G15wDLNptTLuNelkiGmQzX"'
        in page
    )
    assert 'crossorigin="anonymous"' in page and "/static/chart.js" in page
    assert "TradingView Lightweight Charts™ Copyright (с) 2025 TradingView, Inc." in page
    assert 'href="https://www.tradingview.com/"' in page
    # 차트가 없는 화면에는 라이브러리와 출처 표기를 넣지 않는다
    dashboard = client.get("/").text
    assert "lightweight-charts" not in dashboard and "TradingView" not in dashboard
    assert client.get("/static/chart.js").status_code == 200


def test_symbol_page_us_has_no_flow_section(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.US, "AAPL", "Apple", is_watch=False)
    _add_bars(app, "AAPL", [(250.0, 100), (255.5, 100)])
    page = client.get("/symbols/US/AAPL").text
    assert "AAPL · 미장" in page and '<div class="value">255.50</div>' in page
    assert 'data-precision="2"' in page
    assert "수급" not in page and "flow-chart" not in page
    assert "순매수" not in page and "flow-bars" not in page
    assert "관심종목</span>" not in page  # 관심종목이 아니어도 시세는 보인다
    assert '<b class="flat">-</b>' in page  # 봉이 모자라면 20일 수익률이 없다


def test_symbol_page_without_data_shows_guide(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "일봉없음")
    page = client.get("/symbols/KR/000010").text
    assert "일봉이 없어 차트를 그리지 못했습니다" in page and "/admin/collect" in page
    assert "수급 데이터가 없습니다" in page
    assert "price-chart" not in page and "flow-chart" not in page
    assert "lightweight-charts" not in page and "TradingView" not in page


def test_symbol_page_kr_without_flows_shows_guide(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "수급없음")
    _add_bars(app, "000010", [(100, 10), (101, 10)])
    page = client.get("/symbols/KR/000010").text
    assert 'id="price-chart"' in page and 'data-precision="0"' in page
    assert "수급 데이터가 없습니다" in page and "flow-chart" not in page
    assert "flow-bars" not in page


def test_symbol_page_flows_without_bars_still_draws_flow_chart(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "수급만")
    _add_flow(app, "000010", DAY, 3210 * EOK, -40 * EOK)
    page = client.get("/symbols/KR/000010").text
    assert "일봉이 없어 차트를 그리지 못했습니다" in page and "price-chart" not in page
    assert 'id="flow-chart"' in page and "수급 데이터가 없습니다" not in page
    assert "lightweight-charts@5.4.0" in page and "/static/chart.js" in page


def test_symbol_page_flows_on_other_date_than_bar_still_draws_flow_chart(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "어제수급")
    _add_bars(app, "000010", [(100, 10), (101, 10)])
    _add_flow(app, "000010", DAY - dt.timedelta(days=1), 3210 * EOK, -40 * EOK)
    page = client.get("/symbols/KR/000010").text
    assert 'id="flow-chart"' in page and "수급 데이터가 없습니다" not in page


def test_symbol_page_kr_index_and_etf_have_no_flow_section(
    app: FastAPI, client: TestClient
) -> None:
    _add_bars(app, "KOSPI", [(2821.98, 0), (2845.12, 0)])
    _add_symbol(app, Market.KR, "069500", "예시ETF", kind=SymbolKind.ETF)
    _add_bars(app, "069500", [(100, 10), (101, 10)])
    _add_flow(app, "069500", DAY, 3210 * EOK, -40 * EOK)  # 행이 있어도 구역을 두지 않는다
    for path in ("/symbols/KR/KOSPI", "/symbols/KR/069500"):
        page = client.get(path).text
        assert 'id="price-chart"' in page
        assert "수급" not in page and "flow-chart" not in page
        assert "순매수" not in page and "flow-bars" not in page


def test_symbol_page_unknown_symbol_or_market_is_404(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    for path in ("/symbols/KR/999999", "/symbols/US/000010", "/symbols/JP/000010"):
        response = client.get(path)
        assert response.status_code == 404
        assert "종목을 찾지 못했습니다" in response.text and "없는 주소" in response.text


def test_quote_volume_and_change(app: FastAPI) -> None:
    for code, name in [("000010", "일봉없음"), ("000020", "봉하나"), ("000030", "봉둘")]:
        _add_symbol(app, Market.KR, code, name)
    _add_bars(app, "000020", [(71200, 500)])
    _add_bars(app, "000030", [(412500, 1000), (410900, 12_222_643)])
    with app.state.session_factory() as session:
        symbols = [queries.find_symbol(session, Market.KR, f"0000{n}0") for n in (1, 2, 3)]
        empty, single, pair = queries.quotes(session, symbols)
    assert empty.volume is None and empty.change is None
    # 직전 봉이 없으면 거래량만 있다
    assert single.volume == 500 and single.change is None and single.change_pct is None
    assert pair.volume == 12_222_643 and pair.change == -1600


def test_symbol_page_change_line_and_volume(app: FastAPI, client: TestClient) -> None:
    for code, name, bars in [
        ("000010", "하락", [(412500, 1000), (410900, 12_222_643)]),
        ("000020", "보합", [(71200, 500), (71200, 0)]),
        ("000030", "봉하나", [(71200, 500)]),
    ]:
        _add_symbol(app, Market.KR, code, name)
        _add_bars(app, code, bars)
    _add_symbol(app, Market.KR, "000040", "일봉없음")
    page = client.get("/symbols/KR/000010").text
    assert '<div class="chg down">▼ 1,600 (-0.39%)</div>' in page
    assert "<span>거래량</span><b>12,222,643</b>" in page
    page = client.get("/symbols/KR/000020").text
    assert '<div class="chg flat">0 (0.00%)</div>' in page
    assert "<span>거래량</span><b>0</b>" in page
    page = client.get("/symbols/KR/000030").text
    assert '<div class="chg flat">-</div>' in page and "<span>거래량</span><b>500</b>" in page
    page = client.get("/symbols/KR/000040").text
    assert '<div class="chg flat">-</div>' in page and "<span>거래량</span><b>-</b>" in page


def test_dashboard_index_change_points(app: FastAPI, client: TestClient) -> None:
    _add_bars(app, "KOSPI", [(915.20, 0), (912.36, 0)])
    _add_bars(app, "KOSDAQ", [(900.0, 0), (900.004, 0)])
    page = client.get("/").text
    assert '<div class="chg down">▼ 2.84 (-0.31%)</div>' in page
    assert '<div class="chg flat">0.00 (0.00%)</div>' in page  # 반올림해 0이면 기호가 없다


def test_change_filters_follow_displayed_amount() -> None:
    krw = Symbol(market=Market.KR, code="000010", name="원화", kind="stock", currency="KRW")
    usd = Symbol(market=Market.US, code="AAPL", name="달러", kind="stock", currency="USD")
    # 금액은 보이는데 등락률이 0.00%여도 기호와 색은 금액을 따른다
    small = queries.Quote(krw, close=1_000_040, change=40, change_pct=0.004)
    assert web.format_change(small) == "▲ 40 (0.00%)" and web.change_direction(small) == "up"
    dollar = queries.Quote(usd, close=1255.5, change=-1005.495, change_pct=-44.47)
    assert web.format_change(dollar) == "▼ 1,005.50 (-44.47%)"
    assert web.change_direction(dollar) == "down"
    # 직전 종가가 0이면 등락률이 없어 금액도 적지 않는다
    zero_base = queries.Quote(krw, close=100, change=100, change_pct=None)
    assert web.format_change(zero_base) == "-" and web.change_direction(zero_base) == "flat"
    assert web.format_volume(None) == "-" and web.format_volume(1_264_300) == "1,264,300"


def test_number_filters_follow_message_rules() -> None:
    assert web.format_pct(0.004) == "0.00%" and web.format_pct(-0.304) == "-0.30%"
    assert web.format_eok(49_999_999) == "0" and web.format_eok(-12_345 * EOK) == "-12,345"
    assert web.format_ratio(0.94) == "0.9배"
    assert web.format_day(None) == "-" and web.direction(-1) == "down"


def test_number_filters_round_half_away_from_zero() -> None:
    assert web.format_eok(150_000_000) == "+2" and web.format_eok(250_000_000) == "+3"
    assert web.format_eok(-250_000_000) == "-3" and web.format_eok(-50_000_000) == "-1"
    assert web.format_pct(0.125) == "+0.13%" and web.format_pct(-0.305) == "-0.31%"
    assert web.format_pct(0.005) == "+0.01%" and web.format_pct(-0.004) == "0.00%"
    assert web.format_ratio(2.25) == "2.3배" and web.format_ratio(0.05) == "0.1배"
    krw = Symbol(market=Market.KR, code="000010", name="원화", kind="stock", currency="KRW")
    usd = Symbol(market=Market.US, code="AAPL", name="달러", kind="stock", currency="USD")
    assert web.format_price(2.5, krw) == "3" and web.format_price(1234.5, krw) == "1,235"
    assert web.format_price(1.005, usd) == "1.01"


def test_direction_follows_rounded_value() -> None:
    assert web.direction(0.004) == "flat" and web.direction(-0.004) == "flat"
    assert web.direction(0.005) == "up" and web.direction(-0.005) == "down"
    assert web.direction(None) == "flat" and web.direction(0) == "flat"
    assert web.eok_direction(49_999_999) == "flat" and web.eok_direction(-49_999_999) == "flat"
    assert web.eok_direction(50_000_000) == "up" and web.eok_direction(-50_000_000) == "down"
    assert web.eok_direction(None) == "flat"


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
