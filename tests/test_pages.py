import datetime as dt
import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from alpha_desk import queries, settings, web
from alpha_desk.config import Config
from alpha_desk.domain import Account, FiscalPeriod, Market, SymbolKind
from alpha_desk.models import Disclosure, Financial, InvestorFlowDaily, PriceDaily, Symbol
from alpha_desk.web.app import create_app

DAY = dt.date(2026, 12, 24)  # 목요일
EOK = 100_000_000
STATIC = Path(web.__file__).parent / "static"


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
        # 초기 데이터가 넣어 둔 미장 후보 종목(AAPL 등)은 가져다 값을 맞춘다
        symbol = session.scalar(select(Symbol).where(Symbol.market == market, Symbol.code == code))
        if symbol is None:
            symbol = Symbol(market=market, code=code, currency=currency)
            session.add(symbol)
        symbol.name, symbol.kind = name, kind
        for flag, value in values.items():
            setattr(symbol, flag, value)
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
    row = re.search(rf"<tr[^>]*>\s*<td[^>]*><a[^>]*>{name}</a>.*?</tr>", page, re.DOTALL)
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
    assert '<div class="meta">26/12/24 (목)</div>' in page
    assert "기준일 26/12/24 (목)" in page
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
    assert _cells(page, "예시조선") == ["412,500", "+3.13%", "2.3배", "+3,210", "-40", "0", "0"]
    assert 'href="/symbols/KR/000010"' in page
    # 3.125%는 사사오입으로 3.13%다
    assert '<td class="num up" data-sort="3.125">+3.13%</td>' in page
    assert '<td class="num down" data-sort="-4000000000">-40</td>' in page
    assert "기준일 26/12/24 (목)" in page  # 지수 일봉이 없으면 관심종목의 날짜를 쓴다


def test_dashboard_table_without_enough_bars_shows_dash(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "일봉없음")
    _add_symbol(app, Market.KR, "000020", "봉하나")
    _add_symbol(app, Market.KR, "000030", "봉스물")
    _add_bars(app, "000020", [(71200, 500)])
    _add_bars(app, "000030", [(100, 1000)] * 19 + [(99, 3000)])
    page = client.get("/").text
    assert _cells(page, "일봉없음") == ["-", "-", "-", "-", "-", "0", "0"]
    assert _cells(page, "봉하나") == ["71,200", "-", "-", "-", "-", "0", "0"]
    # 이전 봉이 19개뿐이면 등락률만 나온다
    assert _cells(page, "봉스물") == ["99", "-1.00%", "-", "-", "-", "0", "0"]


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


def _row_tag(page: str, name: str) -> str:
    """관심종목 표에서 그 종목 줄의 `<tr>` 태그."""
    row = re.search(rf"(<tr[^>]*>)\s*<td[^>]*><a[^>]*>{name}</a>", page)
    assert row is not None, f"{name} 줄이 없습니다"
    return row.group(1)


def test_dashboard_highlights_rows_at_or_over_move_threshold(
    app: FastAPI, client: TestClient
) -> None:
    for code, name, closes in [
        ("000010", "딱기준", [100, 105]),  # +5.00%
        ("000020", "기준아래", [10_000, 10_499]),  # +4.99%
        ("000030", "반올림기준", [100_000, 104_996]),  # +4.996%는 +5.00%로 적는다
        ("000040", "급락", [100, 95]),  # -5.00%
        ("000050", "하락아래", [10_000, 9_501]),  # -4.99%
        ("000060", "값없음", [100]),
    ]:
        _add_symbol(app, Market.KR, code, name)
        _add_bars(app, code, [(close, 10) for close in closes])
    page = client.get("/").text
    for name in ["딱기준", "반올림기준", "급락"]:
        assert _row_tag(page, name) == '<tr class="hl">', name
    for name in ["기준아래", "하락아래", "값없음"]:
        assert _row_tag(page, name) == "<tr>", name
    # 색만으로 구분하지 않게 등락률을 굵게 적고, 상승·하락 색은 그대로 둔다
    assert re.search(r'<td class="num up big" data-sort="[^"]*">\+5\.00%</td>', page)
    assert re.search(r'<td class="num down big" data-sort="[^"]*">-5\.00%</td>', page)
    assert re.search(r'<td class="num up" data-sort="[^"]*">\+4\.99%</td>', page)
    assert page.count(" big") == 3
    assert _cells(page, "값없음")[1] == "-"


def test_dashboard_highlight_follows_move_setting(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "삼퍼센트")
    _add_bars(app, "000010", [(100, 10), (103, 10)])
    assert _row_tag(client.get("/").text, "삼퍼센트") == "<tr>"
    with app.state.session_factory() as session:
        settings.put(session, "alert.move_pct", 3)
        session.commit()
    assert _row_tag(client.get("/").text, "삼퍼센트") == '<tr class="hl">'


def test_dashboard_does_not_highlight_rows_behind_base_date(
    app: FastAPI, client: TestClient
) -> None:
    """알림과 같은 기준일 규칙이다. 최신 일봉이 그 시장의 기준일보다 앞선 종목은 강조하지 않는다."""
    _add_symbol(app, Market.KR, "000010", "지난날짜")
    _add_bars(app, "000010", [(100, 10), (110, 10)])
    assert _row_tag(client.get("/").text, "지난날짜") == '<tr class="hl">'
    # 지수의 일봉이 하루 더 들어와 기준일이 넘어간다
    with app.state.session_factory() as session:
        kospi = session.scalars(select(Symbol.id).where(Symbol.code == "KOSPI")).one()
        next_day = DAY + dt.timedelta(days=1)
        session.add(
            PriceDaily(symbol_id=kospi, date=next_day, open=1, high=1, low=1, close=1, volume=1)
        )
        session.commit()
    page = client.get("/").text
    assert _row_tag(page, "지난날짜") == "<tr>"
    assert " big" not in page
    assert _cells(page, "지난날짜")[1] == "+10.00%"  # 값은 그대로 적는다


def test_highlight_color_is_defined_for_both_themes() -> None:
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    for theme in ["dark", "light"]:
        block = re.search(rf':root\[data-theme="{theme}"\] \{{(.*?)\}}', css, re.DOTALL)
        assert block is not None and "--row-hl:" in block.group(1), theme
    # 강조하는 줄이 그 변수를 쓰는지만 본다(규칙의 글자까지 견주지 않는다)
    assert re.search(r"tr\.hl\b[^{]*\{[^}]*var\(--row-hl\)", css)
    assert re.search(r"tr\.hl:hover[^{]*\{[^}]*var\(--row-hl\)", css)
    assert re.search(r"tr\.hl td\.big[^{]*\{[^}]*font-weight", css)


def test_dashboard_us_shows_dollar_price_without_flows(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.US, "AAPL", "Apple")
    _add_bars(app, "AAPL", [(250.0, 100), (1255.5, 100)])
    page = client.get("/?market=US").text
    assert _cells(page, "Apple") == ["1,255.50", "+402.20%", "-", "0", "0"]
    assert "S&amp;P 500" in page and "나스닥" in page and "다우" in page
    assert "KOSPI" not in page


def test_dashboard_without_kiwoom_key_and_bars_shows_guide(client: TestClient) -> None:
    page = client.get("/").text
    assert "키움 키가 설정되지 않았습니다" in page
    assert "KIWOOM_APP_KEY" in page and "KIWOOM_SECRET_KEY" in page
    assert 'class="asof"' not in page  # 화면 위의 기준일. 거시지표 표의 "기준일" 열과 다르다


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
    assert "관심종목" in page and "기준일 26/12/24 (목)" in page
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
    # 관심종목인 주식에는 실적, 공시, 뉴스 구역이 있다
    marks = ("요약", 'id="price-chart"', "수급", "실적", "공시", "뉴스")
    order = [page.index(mark) for mark in marks]
    assert order == sorted(order)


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


# --- 종목 상세: 투자 지표, 실적, 공시 ---

# 연속한 네 분기의 기말일. 최근 것부터이며 첫날과 마지막 날의 간격은 273일이다
QUARTERS = [
    (2026, "Q3", dt.date(2026, 9, 30)),
    (2026, "Q2", dt.date(2026, 6, 30)),
    (2026, "Q1", dt.date(2026, 3, 31)),
    (2025, "Q4", dt.date(2025, 12, 31)),
]
# 네 분기 순이익의 합은 44억 원이다
NET_INCOMES = [14 * EOK, 12 * EOK, 10 * EOK, 8 * EOK]
EMPTY_NOTE = "아직 수집된 자료가 없습니다"


def _add_financial(
    app: FastAPI,
    code: str,
    year: int,
    period: str,
    period_end: dt.date,
    currency: str = "KRW",
    **values: int,
) -> None:
    """한 기간의 재무 행을 항목마다 하나씩 넣는다. `values`의 이름은 `Account`의 값이다."""
    with app.state.session_factory() as session:
        symbol_id = session.scalars(select(Symbol.id).where(Symbol.code == code)).one()
        for account, value in values.items():
            session.add(
                Financial(
                    symbol_id=symbol_id,
                    fiscal_year=year,
                    fiscal_period=FiscalPeriod(period),
                    account=Account(account),
                    period_end=period_end,
                    value=value,
                    currency=currency,
                    source="test",
                )
            )
        session.commit()


def _add_trailing(
    app: FastAPI,
    code: str,
    net_incomes: list[int],
    equity: int | None = 300 * EOK,
    shares: int | None = 1_000_000,
    currency: str = "KRW",
) -> None:
    """`QUARTERS`의 앞에서부터 순이익을 넣고, 자본과 주식 수는 가장 최근 분기에 넣는다."""
    for (year, period, period_end), net_income in zip(QUARTERS, net_incomes, strict=False):
        _add_financial(app, code, year, period, period_end, currency, net_income=net_income)
    latest = {"equity": equity, "shares": shares}
    balance = {name: value for name, value in latest.items() if value is not None}
    _add_financial(app, code, *QUARTERS[0], currency, **balance)


def _valuation(
    app: FastAPI, code: str, close: float | None = 50_000, as_of: dt.date = DAY
) -> queries.Valuation:
    with app.state.session_factory() as session:
        symbol = session.scalars(select(Symbol).where(Symbol.code == code)).one()
        return queries.valuation(session, symbol, close, as_of)


def _add_disclosure(
    app: FastAPI,
    code: str,
    source_id: str,
    title: str,
    filed_at: dt.datetime,
    url: str = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=1",
    form_type: str | None = None,
) -> None:
    with app.state.session_factory() as session:
        symbol_id = session.scalars(select(Symbol.id).where(Symbol.code == code)).one()
        session.add(
            Disclosure(
                symbol_id=symbol_id,
                source="edgar" if form_type else "dart",
                source_id=source_id,
                title=title,
                form_type=form_type,
                filed_at=filed_at,
                url=url,
            )
        )
        session.commit()


def _section(page: str, section_id: str) -> str:
    """종목 상세에서 그 구역의 HTML."""
    assert f'id="{section_id}"' in page, f"{section_id} 구역이 없습니다"
    return page.split(f'id="{section_id}"')[1].split("</section>")[0]


def _earnings_rows(page: str) -> list[list[str]]:
    """실적 표의 줄마다 `[기간, 기말일, 매출, 영업이익, 순이익]`."""
    rows = re.findall(r"<tr>\s*<td>.*?</tr>", _section(page, "earnings"), re.DOTALL)
    result = []
    for row in rows:
        label = re.search(r'<td>([^<]*)<span class="sub">([^<]*)</span></td>', row)
        assert label is not None, row
        result.append([*label.groups(), *re.findall(r'<td class="num[^"]*">([^<]*)</td>', row)])
    return result


def test_valuation_uses_latest_four_quarters_equity_and_shares(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    _add_bars(app, "000010", [(49_000, 10), (50_000, 10)])
    _add_trailing(app, "000010", NET_INCOMES)
    # 다섯 번째 분기와 연간 행, 더 오래된 자본과 주식 수는 쓰지 않는다
    _add_financial(app, "000010", 2025, "Q3", dt.date(2025, 9, 30), net_income=9_999 * EOK)
    _add_financial(app, "000010", 2025, "FY", dt.date(2025, 12, 31), net_income=7_777 * EOK)
    _add_financial(app, "000010", 2025, "Q4", dt.date(2025, 12, 31), equity=1, shares=1)
    result = _valuation(app, "000010")
    # 시가총액 500억 원, 순이익 합 44억 원, 자본 300억 원
    assert result.per == 500 / 44 and result.pbr == 500 / 300
    assert result.roe == 44 / 300 * 100
    page = client.get("/symbols/KR/000010").text
    assert "<span>PER</span><b>11.36배</b>" in page
    assert "<span>PBR</span><b>1.67배</b>" in page
    assert "<span>ROE</span><b>14.67%</b>" in page


def test_valuation_with_fewer_than_four_quarters_is_empty(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "세분기")
    _add_bars(app, "000010", [(50_000, 10)])
    _add_trailing(app, "000010", NET_INCOMES[:3])
    # 연간 행은 분기 수에 넣지 않는다
    _add_financial(app, "000010", 2025, "FY", dt.date(2025, 12, 31), net_income=40 * EOK)
    assert _valuation(app, "000010") == queries.Valuation()
    page = client.get("/symbols/KR/000010").text
    for name in ("PER", "PBR", "ROE"):
        assert f"<span>{name}</span><b>-</b>" in page


def test_valuation_with_gap_between_quarters_is_empty(app: FastAPI) -> None:
    _add_symbol(app, Market.KR, "000010", "분기빠짐")
    _add_trailing(app, "000010", NET_INCOMES[:3])
    # 2025년 4분기가 빠져 네 번째 기말일이 365일 전이다
    _add_financial(app, "000010", 2025, "Q3", dt.date(2025, 9, 30), net_income=8 * EOK)
    assert _valuation(app, "000010") == queries.Valuation()


def test_valuation_with_other_currency_is_empty(app: FastAPI) -> None:
    _add_symbol(app, Market.KR, "000010", "달러재무")
    _add_trailing(app, "000010", NET_INCOMES, currency="USD")
    assert _valuation(app, "000010") == queries.Valuation()


def test_valuation_with_loss_has_no_per(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "적자")
    _add_bars(app, "000010", [(50_000, 10)])
    _add_trailing(app, "000010", [-20 * EOK, -12 * EOK, -10 * EOK, -2 * EOK])
    result = _valuation(app, "000010")
    assert result.per is None and result.pbr == 500 / 300 and result.roe == -44 / 300 * 100
    page = client.get("/symbols/KR/000010").text
    assert "<span>PER</span><b>-</b>" in page and "<span>ROE</span><b>-14.67%</b>" in page
    _add_symbol(app, Market.KR, "000020", "본전")
    _add_trailing(app, "000020", [10 * EOK, -10 * EOK, 5 * EOK, -5 * EOK])
    zero = _valuation(app, "000020")
    assert zero.per is None and zero.roe == 0


def test_valuation_with_non_positive_equity_has_no_pbr_and_roe(app: FastAPI) -> None:
    _add_symbol(app, Market.KR, "000010", "자본잠식")
    _add_trailing(app, "000010", NET_INCOMES, equity=-10 * EOK)
    result = _valuation(app, "000010")
    assert result.per == 500 / 44 and result.pbr is None and result.roe is None
    _add_symbol(app, Market.KR, "000020", "자본영")
    _add_trailing(app, "000020", NET_INCOMES, equity=0)
    assert _valuation(app, "000020") == queries.Valuation(per=500 / 44)
    _add_symbol(app, Market.KR, "000030", "자본없음")
    _add_trailing(app, "000030", NET_INCOMES, equity=None)
    assert _valuation(app, "000030") == queries.Valuation()


def test_valuation_without_close_has_only_roe(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "일봉없음")
    _add_trailing(app, "000010", NET_INCOMES)
    assert _valuation(app, "000010", None) == queries.Valuation(roe=44 / 300 * 100)
    _fix_time(app)  # 일봉이 없으면 기준일은 오늘(한국 날짜)이다
    page = client.get("/symbols/KR/000010").text
    assert "<span>PER</span><b>-</b>" in page and "<span>PBR</span><b>-</b>" in page
    assert "<span>ROE</span><b>14.67%</b>" in page


def test_valuation_shares_may_be_older_than_equity(app: FastAPI) -> None:
    _add_symbol(app, Market.KR, "000010", "주식수옛값")
    # 국내 1·3분기에는 주식 수가 없다. 자본은 3분기, 주식 수는 2분기 값이다
    _add_trailing(app, "000010", NET_INCOMES, shares=None)
    _add_financial(app, "000010", *QUARTERS[1], shares=2_000_000)
    _add_financial(app, "000010", *QUARTERS[3], shares=1)
    result = _valuation(app, "000010")
    assert result.per == 1000 / 44 and result.pbr == 1000 / 300
    _add_symbol(app, Market.KR, "000020", "주식수없음")
    _add_trailing(app, "000020", NET_INCOMES, shares=None)
    assert _valuation(app, "000020") == queries.Valuation(roe=44 / 300 * 100)


LATEST_END = QUARTERS[0][2]
FULL = queries.Valuation(per=500 / 44, pbr=500 / 300, roe=44 / 300 * 100)


def _add_spaced_quarters(app: FastAPI, code: str, gaps: tuple[int, int, int]) -> None:
    """가장 최근 기말일에서 `gaps`일씩 거슬러 간 네 분기의 순이익과 최근 분기의 자본, 주식 수."""
    ends = [LATEST_END - dt.timedelta(days=sum(gaps[:count])) for count in range(4)]
    for (year, period, _), period_end, net_income in zip(QUARTERS, ends, NET_INCOMES, strict=True):
        _add_financial(app, code, year, period, period_end, net_income=net_income)
    _add_financial(app, code, *QUARTERS[0], equity=300 * EOK, shares=1_000_000)


def test_valuation_span_boundaries(app: FastAPI) -> None:
    # 첫 기말일과 마지막 기말일의 간격이 240~300일(양 끝 포함)이면 연속한 네 분기로 본다
    spans = {"000240": (240, True), "000300": (300, True), "000239": (239, False)}
    spans["000301"] = (301, False)
    for code, (span, counted) in spans.items():
        _add_symbol(app, Market.KR, code, f"간격{span}")
        _add_spaced_quarters(app, code, (80, 80, span - 160))
        assert _valuation(app, code) == (FULL if counted else queries.Valuation()), span


def test_valuation_with_53_week_year_is_counted(app: FastAPI) -> None:
    _add_symbol(app, Market.US, "NVDA", "NVIDIA")
    # 53주 회계연도에는 한 분기가 14주(97일 안팎)여서 네 분기의 간격이 280일이 된다
    ends = [LATEST_END - dt.timedelta(days=days) for days in (0, 91, 188, 280)]
    for (year, period, _), period_end, net_income in zip(QUARTERS, ends, NET_INCOMES, strict=True):
        _add_financial(app, "NVDA", year, period, period_end, "USD", net_income=net_income)
    _add_financial(app, "NVDA", *QUARTERS[0], "USD", equity=300 * EOK, shares=1_000_000)
    assert _valuation(app, "NVDA") == FULL


def test_valuation_with_stale_financials_is_empty(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "옛재무")
    _add_trailing(app, "000010", NET_INCOMES)
    # 가장 최근 분기의 기말일이 기준일에서 200일을 넘으면 세 지표를 모두 비운다
    day = dt.timedelta(days=1)
    assert _valuation(app, "000010", as_of=LATEST_END + 200 * day) == FULL
    assert _valuation(app, "000010", as_of=LATEST_END + 201 * day) == queries.Valuation()
    # 화면의 기준일은 최신 일봉의 날짜이고, 일봉이 없으면 오늘(한국 날짜)이다
    _fix_time(app, NOW + 300 * day)
    page = client.get("/symbols/KR/000010").text
    assert page.count("<b>-</b>") == 5  # PER, PBR, ROE, 거래량, 거래량 배수
    _add_bars(app, "000010", [(50_000, 10)])  # 일봉의 날짜(`DAY`)에서는 85일 전 재무다
    page = client.get("/symbols/KR/000010").text
    assert "<span>PER</span><b>11.36배</b>" in page and "<span>ROE</span><b>14.67%</b>" in page


def test_valuation_with_equity_of_older_quarter_has_only_per(app: FastAPI) -> None:
    _add_symbol(app, Market.KR, "000010", "자본옛값")
    _add_trailing(app, "000010", NET_INCOMES, equity=None)
    # 자본이 순이익의 가장 최근 분기와 다른 분기 것이면 PBR과 ROE를 내지 않는다
    _add_financial(app, "000010", *QUARTERS[1], equity=300 * EOK)
    assert _valuation(app, "000010") == queries.Valuation(per=500 / 44)


def test_valuation_with_shares_older_than_a_year_has_only_roe(app: FastAPI) -> None:
    _add_symbol(app, Market.KR, "000010", "주식수옛값")
    _add_trailing(app, "000010", NET_INCOMES, shares=None)
    day = dt.timedelta(days=1)
    _add_financial(app, "000010", 2025, "Q4", LATEST_END - 300 * day, shares=1_000_000)
    # 주식 수의 기말일이 기준일에서 366일 이내면 쓰고, 넘으면 PER과 PBR을 비운다
    assert _valuation(app, "000010", as_of=LATEST_END + 66 * day) == FULL
    only_roe = queries.Valuation(roe=44 / 300 * 100)
    assert _valuation(app, "000010", as_of=LATEST_END + 67 * day) == only_roe


def test_valuation_with_non_positive_market_cap_has_only_roe(app: FastAPI) -> None:
    only_roe = queries.Valuation(roe=44 / 300 * 100)
    _add_symbol(app, Market.KR, "000010", "종가영")
    _add_trailing(app, "000010", NET_INCOMES)
    assert _valuation(app, "000010", 0) == only_roe
    _add_symbol(app, Market.KR, "000020", "주식수영")
    _add_trailing(app, "000020", NET_INCOMES, shares=0)
    assert _valuation(app, "000020") == only_roe


def test_symbol_page_valuation_only_for_watched_stocks(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "069500", "예시ETF", kind=SymbolKind.ETF)
    _add_symbol(app, Market.KR, "000010", "관심아님", is_watch=False)
    for code in ("069500", "000010"):
        # 계산할 재무가 있어도 관심종목인 주식이 아니면 시세만 보여 준다
        _add_bars(app, code, [(49_000, 10), (50_000, 10)])
        _add_trailing(app, code, NET_INCOMES)
        assert _valuation(app, code) == FULL
        page = client.get(f"/symbols/KR/{code}").text
        for name in ("PER", "PBR", "ROE"):
            assert f"<span>{name}</span><b>-</b>" in page
        assert '<div class="value">50,000</div>' in page


def test_earnings_table_blanks_amounts_in_other_currency(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "통화바뀜")
    _add_financial(app, "000010", *QUARTERS[0], revenue=100 * EOK, net_income=10 * EOK)
    _add_financial(app, "000010", *QUARTERS[1], "USD", revenue=5_000_000, net_income=1_000_000)
    _add_financial(app, "000010", *QUARTERS[2], revenue=90 * EOK)
    page = client.get("/symbols/KR/000010").text
    # 단위는 가장 최근 행의 통화다. 통화가 다른 행은 줄만 남기고 금액을 비운다
    assert _earnings_rows(page) == [
        ["FY2026 Q3", "26/09/30", "100", "-", "10"],
        ["FY2026 Q2", "26/06/30", "-", "-", "-"],
        ["FY2026 Q1", "26/03/31", "90", "-", "-"],
    ]
    assert '<span class="right">분기 · 억 원</span>' in _section(page, "earnings")


def test_earnings_table_with_quarters_and_annual_rows_shows_quarters_only(
    app: FastAPI, client: TestClient
) -> None:
    # 지금 동작을 고정한다: 분기 행이 하나라도 있으면 연간 행은 싣지 않는다.
    # 4분기 없이 연간만 있는 해(2025)는 표에서 빠지고 투자 지표의 분기 수에도 들지 않는다
    _add_symbol(app, Market.KR, "000010", "분기연간섞임")
    _add_bars(app, "000010", [(50_000, 10)])
    _add_trailing(app, "000010", NET_INCOMES[:3])
    _add_financial(app, "000010", 2025, "FY", dt.date(2025, 12, 31), revenue=7_777 * EOK)
    _add_financial(app, "000010", 2025, "Q3", dt.date(2025, 9, 30), revenue=70 * EOK)
    page = client.get("/symbols/KR/000010").text
    rows = _earnings_rows(page)
    assert [row[0] for row in rows] == ["FY2026 Q3", "FY2026 Q2", "FY2026 Q1", "FY2025 Q3"]
    assert rows[-1] == ["FY2025 Q3", "25/09/30", "70", "-", "-"]
    section = _section(page, "earnings")
    assert "7,777" not in section and '<span class="right">분기 · 억 원</span>' in section
    assert _valuation(app, "000010") == queries.Valuation()
    with app.state.session_factory() as session:
        assert not queries.earnings(session, _symbol_id(app, "000010")).annual


def test_earnings_table_shows_latest_eight_quarters(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    ends = [(3, 31), (6, 30), (9, 30), (12, 31)]
    # 2024년 2분기부터 2026년 3분기까지 열 분기. 매출은 분기마다 1,000억 원씩 는다
    periods = [(year, q) for year in (2024, 2025, 2026) for q in range(1, 5)][1:11]
    for index, (year, q) in enumerate(periods):
        _add_financial(
            app,
            "000010",
            year,
            f"Q{q}",
            dt.date(year, *ends[q - 1]),
            revenue=(30_000 + 1000 * index) * EOK,
            operating_income=-180 * EOK if index == 9 else 2_000 * EOK,
        )
    # 순이익은 최근 분기에만 있고, 연간 행은 분기가 있으면 싣지 않는다
    _add_financial(app, "000010", *QUARTERS[0], net_income=1_234 * EOK + 50_000_000)
    _add_financial(app, "000010", 2025, "FY", dt.date(2025, 12, 31), revenue=999_999 * EOK)
    page = client.get("/symbols/KR/000010").text
    rows = _earnings_rows(page)
    assert len(rows) == 8
    assert rows[0] == ["FY2026 Q3", "26/09/30", "39,000", "-180", "1,235"]  # 사사오입
    assert rows[1] == ["FY2026 Q2", "26/06/30", "38,000", "2,000", "-"]
    assert [row[0] for row in rows[2:]] == [
        "FY2026 Q1",
        "FY2025 Q4",
        "FY2025 Q3",
        "FY2025 Q2",
        "FY2025 Q1",
        "FY2024 Q4",
    ]
    section = _section(page, "earnings")
    assert '<span class="right">분기 · 억 원</span>' in section and "table-wrap" in section
    assert section.count('<td class="num down">') == 1  # 적자만 색을 칠한다
    assert "999,999" not in section and EMPTY_NOTE not in section


def test_earnings_table_us_uses_million_dollars_and_fiscal_year(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.US, "NVDA", "NVIDIA")
    # 회계연도는 올해보다 클 수 있고, 금융업처럼 없는 항목은 비운다
    _add_financial(
        app,
        "NVDA",
        2027,
        "Q3",
        dt.date(2026, 10, 25),
        "USD",
        revenue=102_466_500_000,
        net_income=-1_499_999,
    )
    page = client.get("/symbols/US/NVDA").text
    assert _earnings_rows(page) == [["FY2027 Q3", "26/10/25", "102,467", "-", "-1"]]
    assert '<span class="right">분기 · 백만 달러</span>' in _section(page, "earnings")


def test_earnings_table_with_only_annual_rows_shows_fiscal_years(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "연간만")
    for year in range(2016, 2026):
        _add_financial(app, "000010", year, "FY", dt.date(year, 12, 31), revenue=year * EOK)
    # 자본과 주식 수만 있는 분기는 실적 표의 줄이 아니다
    _add_financial(app, "000010", *QUARTERS[0], equity=300 * EOK, shares=1_000_000)
    page = client.get("/symbols/KR/000010").text
    rows = _earnings_rows(page)
    assert [row[0] for row in rows] == [f"FY{year}" for year in range(2025, 2017, -1)]
    assert rows[0] == ["FY2025", "25/12/31", "2,025", "-", "-"]
    assert '<span class="right">연간 · 억 원</span>' in _section(page, "earnings")
    with app.state.session_factory() as session:
        assert queries.earnings(session, _symbol_id(app, "000010")).annual


def test_disclosures_show_latest_twenty_with_links(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    # 국내 공시는 접수일 0시(한국 시각)여서 UTC로는 전날 15시다
    first = dt.datetime(2026, 12, 1, 15, 0, tzinfo=dt.UTC)
    for index in range(22):
        _add_disclosure(
            app,
            "000010",
            f"2026{index:04d}",
            f"공시제목{index:02d}",
            first + dt.timedelta(days=index),
            url=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={index}",
        )
    section = _section(client.get("/symbols/KR/000010").text, "disclosures")
    items = re.findall(r"<li><time>([^<]*)</time><a ([^>]*)>([^<]*)</a></li>", section)
    assert len(items) == 20 and section.count("<li>") == 20
    assert [title for _, _, title in items] == [f"공시제목{n:02d}" for n in range(21, 1, -1)]
    # UTC 12월 22일 15시는 한국 날짜로 12월 23일이다
    assert items[0][0] == "26/12/23" and items[-1][0] == "26/12/04"
    assert items[0][1] == (
        'href="https://dart.fss.or.kr/dsaf001/main.do?rcpNo=21" '
        'target="_blank" rel="noopener noreferrer"'
    )
    assert '<span class="right">최근 20건</span>' in section
    assert 'class="meta"' not in section  # 국내 공시에는 서식 열이 없다


def test_disclosures_us_show_form_type_and_korean_date(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.US, "AAPL", "Apple")
    filed = dt.datetime(2026, 10, 30, 20, 30, tzinfo=dt.UTC)  # 한국시간 10월 31일 05:30
    url = "https://www.sec.gov/Archives/edgar/data/320193/a.htm"
    _add_disclosure(app, "AAPL", "0001", "Quarterly report", filed, url, form_type="10-Q")
    _add_disclosure(app, "AAPL", "0002", "Current report", filed - dt.timedelta(hours=6), url)
    section = _section(client.get("/symbols/US/AAPL").text, "disclosures")
    assert (
        f'<li><time>26/10/31</time><a href="{url}" target="_blank" rel="noopener noreferrer">'
        'Quarterly report</a><span class="meta">10-Q</span></li>'
    ) in section
    # 같은 UTC 날짜라도 한국시간으로 자정 전이면 그날이다. 서식이 없으면 `-`다
    assert "<time>26/10/30</time>" in section and '<span class="meta">-</span>' in section


def test_disclosures_escape_title_and_do_not_link_unsafe_url(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    filed = dt.datetime(2026, 12, 23, 15, 0, tzinfo=dt.UTC)
    _add_disclosure(app, "000010", "1", "<script>alert(1)</script>", filed)
    _add_disclosure(app, "000010", "2", "위험한주소", filed, url="javascript:alert(1)")
    _add_disclosure(app, "000010", "3", "상대주소", filed, url="/admin/collect")
    _add_disclosure(app, "000010", "4", "따옴표", filed, url='https://example.com/"onclick="x')
    section = _section(client.get("/symbols/KR/000010").text, "disclosures")
    assert "<script>" not in section and "&lt;script&gt;alert(1)&lt;/script&gt;" in section
    # http(s)가 아닌 주소는 글자만 보여 준다
    assert "javascript:" not in section and "<span>위험한주소</span>" in section
    assert "/admin/collect" not in section and "<span>상대주소</span>" in section
    assert section.count("<a ") == 2 and '"onclick="' not in section
    assert web.is_http_url("HTTPS://example.com") and not web.is_http_url(" https://example.com")
    assert not web.is_http_url(None) and not web.is_http_url("data:text/html,x")


def test_symbol_page_company_sections_only_for_watched_stocks(
    app: FastAPI, client: TestClient
) -> None:
    filed = dt.datetime(2026, 12, 23, 15, 0, tzinfo=dt.UTC)
    _add_symbol(app, Market.KR, "069500", "예시ETF", kind=SymbolKind.ETF)
    _add_symbol(app, Market.KR, "000010", "관심아님", is_watch=False)
    for code in ("069500", "000010", "KOSPI"):
        # 행이 있어도 구역을 두지 않는다
        _add_financial(app, code, *QUARTERS[0], revenue=100 * EOK)
        _add_disclosure(app, code, f"id-{code}", "공시제목", filed)
        page = client.get(f"/symbols/KR/{code}").text
        assert "실적" not in page and "공시" not in page
        assert 'id="earnings"' not in page and 'id="disclosures"' not in page
        assert EMPTY_NOTE not in page


def test_symbol_page_company_sections_without_data_show_note(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "자료없음")
    _add_symbol(app, Market.US, "AAPL", "Apple")
    for path in ("/symbols/KR/000010", "/symbols/US/AAPL"):
        page = client.get(path).text
        assert EMPTY_NOTE in _section(page, "earnings")
        assert EMPTY_NOTE in _section(page, "disclosures")
        assert EMPTY_NOTE in _section(page, "news")
        assert page.count(EMPTY_NOTE) == 3 and "<table" not in page and "<li>" not in page


def test_financial_filters_round_half_up() -> None:
    assert web.format_multiple(11.365) == "11.37배" and web.format_multiple(1.004) == "1.00배"
    assert web.format_multiple(1234.5) == "1,234.50배" and web.format_multiple(None) == "-"
    assert web.format_percent(14.665) == "14.67%" and web.format_percent(-0.125) == "-0.13%"
    assert web.format_percent(0) == "0.00%" and web.format_percent(None) == "-"
    assert web.format_amount(150_000_000, "KRW") == "2" and web.format_amount(None, "KRW") == "-"
    assert web.format_amount(-2_500_000, "USD") == "-3" and web.format_amount(0, "USD") == "0"
    # 표에 0으로 적히는 작은 적자는 색을 칠하지 않는다
    assert not web.amount_negative(-49_999_999, "KRW") and web.amount_negative(-50_000_000, "KRW")
    assert web.amount_unit("KRW") == "억 원" and web.amount_unit("USD") == "백만 달러"
    assert web.format_kst_date(dt.datetime(2026, 12, 23, 15, 0, tzinfo=dt.UTC)) == "26/12/24"
    # 반올림한 값이 0이면 부호를 떼고, 0이 아니면 남긴다
    assert web.format_multiple(-0.004) == "0.00배" and web.format_percent(-0.004) == "0.00%"
    assert web.format_multiple(-0.005) == "-0.01배" and web.format_ratio(-0.04) == "0.0배"


def test_date_filters_use_two_digit_year_with_slashes() -> None:
    assert web.format_date(dt.date(2026, 1, 5)) == "26/01/05" and web.format_date(None) == "-"
    assert web.format_day(dt.date(2026, 12, 24)) == "26/12/24 (목)" and web.format_day(None) == "-"
    # 시각은 한국시간으로 바꾼 뒤의 날짜를 적는다(UTC 12월 31일 15:04는 한국 1월 1일 00:04)
    late = dt.datetime(2026, 12, 31, 15, 4, tzinfo=dt.UTC)
    assert web.format_kst(late) == "27/01/01 00:04" and web.format_kst(None) == "-"
    assert web.format_kst_date(late) == "27/01/01" and web.format_kst_date(None) == "-"


# 한국시간 12월 24일 10시. 한국 날짜로 오늘은 24일, 어제는 23일이다
NOW = dt.datetime(2026, 12, 24, 1, 0, tzinfo=dt.UTC)
# 한국 날짜 0시(국내 공시의 접수 시각)를 UTC로 적은 것
KST_22 = dt.datetime(2026, 12, 21, 15, 0, tzinfo=dt.UTC)
KST_23 = dt.datetime(2026, 12, 22, 15, 0, tzinfo=dt.UTC)
KST_24 = dt.datetime(2026, 12, 23, 15, 0, tzinfo=dt.UTC)
NO_DISCLOSURES = "아직 수집된 공시가 없습니다"


def _fix_time(app: FastAPI, now: dt.datetime = NOW) -> None:
    app.dependency_overrides[web.current_time] = lambda: now


def _recent(page: str) -> list[tuple[str, str, str, str]]:
    """대시보드 최근 공시의 줄마다 `(접수일, 종목 주소, 종목 이름, 제목)`."""
    return re.findall(
        r'<li><time>([^<]*)</time><a class="who" href="([^"]*)">([^<]*)</a>'
        r"<(?:a|span)[^>]*>([^<]*)</(?:a|span)></li>",
        _section(page, "disclosures"),
    )


def test_dashboard_recent_disclosures_show_latest_ten_in_order(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    _add_symbol(app, Market.KR, "000020", "예시방산")
    first = dt.datetime(2026, 12, 1, 15, 0, tzinfo=dt.UTC)
    for index in range(12):
        code = "000010" if index % 2 else "000020"
        _add_disclosure(
            app, code, f"n{index}", f"공시제목{index:02d}", first, url=f"https://d/{index}"
        )
    # 접수 시각이 가장 늦은 한 건. 나머지는 시각이 같아 나중에 넣은 것(`id`가 큰 것)이 앞선다
    _add_disclosure(app, "000010", "late", "가장늦은공시", first + dt.timedelta(days=1))
    page = client.get("/").text
    items = _recent(page)
    section = _section(page, "disclosures")
    assert len(items) == 10 and section.count("<li>") == 10
    assert [title for *_, title in items] == ["가장늦은공시"] + [
        f"공시제목{n:02d}" for n in range(11, 2, -1)
    ]
    # UTC 12월 2일 15시는 한국 날짜로 12월 3일이다
    assert items[0][:3] == ("26/12/03", "/symbols/KR/000010", "예시조선")
    assert items[1][:3] == ("26/12/02", "/symbols/KR/000010", "예시조선")
    assert items[2][:3] == ("26/12/02", "/symbols/KR/000020", "예시방산")
    assert (
        '<a href="https://d/11" target="_blank" rel="noopener noreferrer">공시제목11</a>' in section
    )
    assert NO_DISCLOSURES not in page


def test_dashboard_recent_disclosures_follow_market_tab(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    _add_symbol(app, Market.US, "AAPL", "Apple")
    _add_disclosure(app, "000010", "kr", "국내공시", KST_24)
    # 한국시간 10월 31일 05:30
    filed = dt.datetime(2026, 10, 30, 20, 30, tzinfo=dt.UTC)
    _add_disclosure(app, "AAPL", "us", "Quarterly report", filed, form_type="10-Q")
    kr, us = client.get("/").text, client.get("/?market=US").text
    assert _recent(kr) == [("26/12/24", "/symbols/KR/000010", "예시조선", "국내공시")]
    assert _recent(us) == [("26/10/31", "/symbols/US/AAPL", "Apple", "Quarterly report")]
    assert "Quarterly report" not in kr and "국내공시" not in us


def test_dashboard_recent_disclosures_skip_inactive_and_unwatched(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "꺼진종목", is_active=False)
    _add_symbol(app, Market.KR, "000020", "관심아님", is_watch=False)
    for code in ("000010", "000020", "KOSPI"):
        _add_disclosure(app, code, f"id-{code}", "숨길공시", KST_24)
    page = client.get("/").text
    assert "숨길공시" not in page and "<li>" not in _section(page, "disclosures")
    assert NO_DISCLOSURES in _section(page, "disclosures")


def test_dashboard_recent_disclosures_empty_shows_note(app: FastAPI, client: TestClient) -> None:
    for path in ("/", "/?market=US"):
        section = _section(client.get(path).text, "disclosures")
        assert "최근 공시" in section and NO_DISCLOSURES in section and "<ul" not in section
    # 관심종목이 있어도 공시가 없으면 같은 문구다
    _add_symbol(app, Market.KR, "000010", "예시조선")
    assert NO_DISCLOSURES in _section(client.get("/").text, "disclosures")


def test_dashboard_recent_disclosures_escape_title_and_do_not_link_unsafe_url(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "예시<b>조선")
    _add_disclosure(app, "000010", "1", "<script>alert(1)</script>", KST_24)
    _add_disclosure(app, "000010", "2", "위험한주소", KST_24, url="javascript:alert(1)")
    _add_disclosure(app, "000010", "3", "상대주소", KST_24, url="/admin/collect")
    _add_disclosure(app, "000010", "4", "따옴표", KST_24, url='https://example.com/"onclick="x')
    section = _section(client.get("/").text, "disclosures")
    assert "<script>" not in section and "&lt;script&gt;alert(1)&lt;/script&gt;" in section
    assert "<b>" not in section and "예시&lt;b&gt;조선" in section
    # http(s)가 아닌 주소는 글자만 보여 준다
    assert "javascript:" not in section and "<span>위험한주소</span>" in section
    assert "/admin/collect" not in section and "<span>상대주소</span>" in section
    assert section.count('target="_blank" rel="noopener noreferrer"') == 2
    assert '"onclick="' not in section


def test_dashboard_new_disclosure_count_many_zero_and_dash(
    app: FastAPI, client: TestClient
) -> None:
    _fix_time(app)
    _add_symbol(app, Market.KR, "000010", "공시셋")
    _add_symbol(app, Market.KR, "000020", "공시없음")
    _add_symbol(app, Market.KR, "069500", "예시ETF", kind=SymbolKind.ETF)
    for index, filed in enumerate([KST_24, KST_24, KST_23]):
        _add_disclosure(app, "000010", f"a{index}", "공시", filed)
    # 주식이 아닌 종목은 행이 있어도 세지 않는다
    _add_disclosure(app, "069500", "etf", "공시", KST_24)
    page = client.get("/").text
    assert _cells(page, "공시셋")[5:] == ["3", "0"]
    assert _cells(page, "공시없음")[5:] == ["0", "0"]
    assert _cells(page, "예시ETF")[5:] == ["-", "-"]
    # 정렬 값은 숫자이고, 값이 없는 칸은 비워 맨 뒤로 보낸다. 0건은 흐리게 적는다
    assert '<td class="num" data-sort="3">3</td>' in page
    assert '<td class="num flat" data-sort="0">0</td>' in page
    # 일봉이 없는 세 줄의 시세 다섯 칸, 그리고 ETF의 공시 칸과 뉴스 칸
    assert page.count('<td class="num flat" data-sort="">-</td>') == 3 * 5 + 2


def test_dashboard_new_disclosure_count_uses_korean_dates(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    second = dt.timedelta(seconds=1)
    _add_symbol(app, Market.KR, "000010", "그제접수")
    _add_disclosure(app, "000010", "b1", "공시", KST_22)
    _add_disclosure(app, "000010", "b2", "공시", KST_23 - second)  # 한국시간 22일 23:59:59
    _add_symbol(app, Market.KR, "000020", "어제오늘")
    _add_disclosure(app, "000020", "c1", "공시", KST_23)  # UTC로는 22일이지만 한국 날짜로 어제다
    _add_disclosure(app, "000020", "c2", "공시", KST_24)  # UTC로는 23일이지만 한국 날짜로 오늘이다
    _add_disclosure(app, "000020", "c3", "공시", KST_24 + dt.timedelta(days=1) - second)
    _add_symbol(app, Market.KR, "000030", "내일접수")
    # UTC로는 오늘(24일 15시)이지만 한국 날짜로 내일이다
    _add_disclosure(app, "000030", "d1", "공시", KST_24 + dt.timedelta(days=1))
    page = client.get("/").text
    assert _cells(page, "그제접수")[5] == "0"
    assert _cells(page, "어제오늘")[5] == "3"
    assert _cells(page, "내일접수")[5] == "0"
    # 한국시간 25일 01시(UTC 24일 16시)가 되면 오늘은 25일, 어제는 24일이다
    _fix_time(app, dt.datetime(2026, 12, 24, 16, 0, tzinfo=dt.UTC))
    page = client.get("/").text
    assert _cells(page, "그제접수")[5] == "0"
    assert _cells(page, "어제오늘")[5] == "2"
    assert _cells(page, "내일접수")[5] == "1"


def test_dashboard_new_disclosure_count_us_market(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    _add_symbol(app, Market.US, "AAPL", "Apple")
    # 한국시간 23일 06:30(어제)과 22일 06:30(그제)
    _add_disclosure(
        app, "AAPL", "u1", "Current report", KST_24 - dt.timedelta(hours=17, minutes=30)
    )
    _add_disclosure(app, "AAPL", "u2", "Old report", KST_22 + dt.timedelta(hours=6, minutes=30))
    assert _cells(client.get("/?market=US").text, "Apple")[3:] == ["1", "0"]


def test_disclosure_counts_and_market_disclosures_query(app: FastAPI) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    _add_symbol(app, Market.KR, "000020", "공시없음")
    _add_disclosure(app, "000010", "1", "첫공시", KST_23)
    _add_disclosure(app, "000010", "2", "둘째공시", KST_24)
    ids = [_symbol_id(app, "000010"), _symbol_id(app, "000020")]
    with app.state.session_factory() as session:
        # 끝 시각은 범위에 넣지 않는다. 공시가 없는 종목은 결과에 없다
        assert queries.disclosure_counts(session, ids, KST_23, KST_24) == {ids[0]: 1}
        assert queries.disclosure_counts(session, [], KST_22, NOW) == {}
        rows = queries.market_disclosures(session, Market.KR, limit=1)
        assert [(item.title, symbol.name) for item, symbol in rows] == [("둘째공시", "예시조선")]
        assert queries.market_disclosures(session, Market.US) == []


def test_dashboard_same_disclosure_of_two_symbols_shows_and_counts_per_symbol(
    app: FastAPI, client: TestClient
) -> None:
    _fix_time(app)
    # 한 회사의 두 종목은 같은 공시(같은 접수번호)를 종목마다 가진다
    _add_symbol(app, Market.US, "GOOGL", "Alphabet A")
    _add_symbol(app, Market.US, "GOOG", "Alphabet C")
    filed = KST_24 - dt.timedelta(hours=17, minutes=30)  # 한국시간 23일 06:30(어제)
    for code in ("GOOGL", "GOOG"):
        _add_disclosure(app, code, "0001652044-26-000001", "Current report", filed, form_type="8-K")
    page = client.get("/?market=US").text
    # 최근 공시는 종목별로 한 줄씩이다. 시각이 같아 나중에 넣은 것이 앞선다
    assert _recent(page) == [
        ("26/12/23", "/symbols/US/GOOG", "Alphabet C", "Current report"),
        ("26/12/23", "/symbols/US/GOOGL", "Alphabet A", "Current report"),
    ]
    # 신규 공시 수도 종목마다 센다
    assert _cells(page, "Alphabet A")[3:] == ["1", "0"]
    assert _cells(page, "Alphabet C")[3:] == ["1", "0"]
