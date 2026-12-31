"""지난 브리핑 화면."""

import datetime as dt
import re

from fastapi import FastAPI
from fastapi.testclient import TestClient

from alpha_desk.domain import LeadingStatus, Market, Sentiment, SymbolKind
from alpha_desk.models import InvestorFlowDaily, MarketBriefing
from tests.test_macro_pages import _add_event, _add_values
from tests.test_pages import DAY, EOK, _add_bars, _add_disclosure, _add_symbol, _section, _symbol_id
from tests.test_pages_news import _add_earnings, _add_summary
from tests.test_pages_sectors import (
    EMOJI,
    _add_group,
    _add_leader,
    _add_stock,
    _cells,
    _row,
)

# 브리핑을 만든 시각. 한국시간 12월 28일 09:03이다(브리핑 날짜 12월 24일과 다르게 둔다)
CREATED = dt.datetime(2026, 12, 28, 0, 3, tzinfo=dt.UTC)
BODY = "저장된 본문 원문"
NO_BRIEFING = "저장된 브리핑이 없습니다"


def _add_briefing(
    app: FastAPI,
    day: dt.date = DAY,
    market: Market = Market.KR,
    ai_text: str | None = None,
    created_at: dt.datetime = CREATED,
) -> None:
    with app.state.session_factory() as session:
        session.add(
            MarketBriefing(
                market=market, date=day, body=BODY, ai_text=ai_text, created_at=created_at
            )
        )
        session.commit()


def _visible(page: str) -> str:
    """입력 칸의 값과 링크 주소를 뺀 화면. 날짜 모양을 볼 때 쓴다."""
    return re.sub(r'(?:value|href)="[^"]*"', "", page)


def test_briefing_without_any_briefing_shows_guide(app: FastAPI, client: TestClient) -> None:
    response = client.get("/briefing")
    assert response.status_code == 200
    assert NO_BRIEFING in response.text and "브리핑 작업이 한 번 끝나면 보입니다" in response.text
    assert '<a href="/briefing" class="active">브리핑</a>' in response.text
    assert 'type="date"' not in response.text  # 옮겨 갈 날짜가 없다

    # 다른 시장에만 브리핑이 있어도 이 시장은 빈 상태다
    _add_briefing(app, market=Market.US)
    assert NO_BRIEFING in client.get("/briefing?market=KR").text

    asked = client.get("/briefing?date=2026-12-24")
    assert asked.status_code == 404
    # 저장된 브리핑이 하나도 없으면 날짜를 물어도 한 가지 안내만 보인다
    assert NO_BRIEFING in asked.text and "26/12/24의 브리핑이 없습니다" not in asked.text


def test_briefing_defaults_to_latest_day_and_moves_between_days(
    app: FastAPI, client: TestClient
) -> None:
    for day in (22, 23, 24):
        _add_briefing(app, dt.date(2026, 12, day))

    latest = client.get("/briefing").text
    assert "26/12/24 (목) · 작성 26/12/28 09:03" in latest
    assert 'name="date" value="2026-12-24"' in latest
    assert 'href="/briefing?market=KR&amp;date=2026-12-23">← 이전</a>' in latest
    assert '<button class="btn small" type="button" disabled>다음 →</button>' in latest

    middle = client.get("/briefing?market=KR&date=2026-12-23").text
    assert "26/12/23 (수) · 작성" in middle
    assert 'date=2026-12-22">← 이전</a>' in middle and 'date=2026-12-24">다음 →</a>' in middle

    first = client.get("/briefing?date=2026-12-22").text
    assert '<button class="btn small" type="button" disabled>← 이전</button>' in first
    # 빈 날짜(날짜 칸을 비우고 보기)는 가장 최근 날짜다
    assert "26/12/24 (목) · 작성" in client.get("/briefing?market=KR&date=").text


def test_briefing_missing_day_is_404_with_nearest_links(app: FastAPI, client: TestClient) -> None:
    _add_briefing(app, dt.date(2026, 12, 21))
    _add_briefing(app, dt.date(2026, 12, 22))
    _add_briefing(app, dt.date(2026, 12, 28))

    response = client.get("/briefing?date=2026-12-25")

    assert response.status_code == 404
    page = response.text
    assert "26/12/25의 브리핑이 없습니다" in page
    # 가장 가까운 앞뒤 날짜다
    assert 'href="/briefing?market=KR&amp;date=2026-12-22">26/12/22 (화)</a>' in page
    assert 'href="/briefing?market=KR&amp;date=2026-12-28">26/12/28 (월)</a>' in page
    assert "2026-12-21" not in page and 'id="indices"' not in page

    # 뒤쪽 날짜가 없으면 앞 날짜만 준다
    late = client.get("/briefing?date=2026-12-30")
    assert late.status_code == 404
    assert "26/12/28 (월)</a>" in late.text and "26/12/22 (화)</a>" not in late.text


def test_briefing_bad_date_or_market_is_400(app: FastAPI, client: TestClient) -> None:
    _add_briefing(app)
    # `fromisoformat`이 받는 다른 꼴(`20261224`, 주 번호)도 받지 않는다
    for query in (
        "date=12-24",
        "date=2026-13-01",
        "date=어제",
        "date=20261224",
        "date=2026-W52-4",
        "market=JP",
    ):
        assert client.get(f"/briefing?{query}").status_code == 400, query
    assert "날짜 형식이 올바르지 않습니다" in client.get("/briefing?date=12-24").text


def test_briefing_kr_shows_all_sections(app: FastAPI, client: TestClient) -> None:
    _add_briefing(app, ai_text="외국인 매수가 이어지며 KOSPI가 올랐다.")
    _add_bars(app, "KOSPI", [(108.0, 0), (110.0, 0)])
    _add_bars(app, "KOSDAQ", [(900.0, 0)] * 2)
    with app.state.session_factory() as session:
        session.add(
            InvestorFlowDaily(
                symbol_id=_symbol_id(app, "KOSPI"),
                date=DAY,
                foreign_net=3210 * EOK,
                institution_net=-1150 * EOK,
                individual_net=-2060 * EOK,
            )
        )
        session.commit()
    ship = _add_group(app, "조선", (18.0, 45.0), change=4.1)
    robot = _add_group(app, "로봇", (2.0, 1.0), change=6.2)
    old = _add_group(app, "2차전지", (6.0, -4.0), change=-1.8)
    _add_leader(app, ship, LeadingStatus.KEEP, 12)
    _add_leader(app, old, LeadingStatus.EXIT, 26)
    _add_symbol(app, Market.KR, "000010", "예시조선")
    _add_symbol(app, Market.KR, "000020", "예시게임")
    _add_symbol(app, Market.KR, "000030", "늦은종목")
    _add_symbol(app, Market.KR, "069500", "예시ETF", kind=SymbolKind.ETF)
    _add_stock(app, ship, "000010", 1, 32.0, 5210 * EOK)
    _add_bars(app, "000010", [(400000, 10), (412500, 10)])
    _add_bars(app, "000020", [(25000, 10), (23150, 10)])
    _add_bars(app, "069500", [(30000, 10), (30000, 10)])
    _add_values(app, "USD_KRW", {DAY - dt.timedelta(days=1): 1389.5, DAY: 1385.2})
    _add_values(app, "WTI", {DAY - dt.timedelta(days=2): 72.0, DAY - dt.timedelta(days=1): 71.2})
    # 이벤트의 기준일은 브리핑을 만든 날(12월 28일)이다. 그날부터 7일 뒤(1월 4일)까지를 싣는다
    _add_event(app, dt.date(2026, 12, 26), "기준일 앞 이벤트", importance="high")
    _add_event(app, dt.date(2026, 12, 31), "연말 휴장", importance="high", note="국장")
    _add_event(app, dt.date(2026, 12, 30), "보통 이벤트")
    _add_event(app, dt.date(2027, 1, 5), "기간 밖 이벤트", importance="high")
    # 공시는 브리핑 날짜의 한국 0시부터 24시간이다
    _add_disclosure(
        app, "000010", "1", "단일판매·공급계약체결", dt.datetime(2026, 12, 23, 15, 0, tzinfo=dt.UTC)
    )
    _add_disclosure(
        app, "000010", "2", "전날 공시", dt.datetime(2026, 12, 23, 14, 59, tzinfo=dt.UTC)
    )
    _add_disclosure(
        app, "000020", "3", "다음 날 공시", dt.datetime(2026, 12, 24, 15, 0, tzinfo=dt.UTC)
    )
    _add_summary(app, "000010", DAY, "대형 수주 소식이 전해졌다.", Sentiment.POSITIVE)
    _add_summary(app, "000020", DAY, "신작 출시가 미뤄졌다.", Sentiment.NEGATIVE)
    _add_summary(app, "000020", DAY - dt.timedelta(days=1), "전날 요약")

    response = client.get("/briefing")

    assert response.status_code == 200
    page = response.text
    assert "26/12/24 (목) · 작성 26/12/28 09:03" in page
    assert "수치는 지금 저장된 값이라 그날 보낸 메시지와 다를 수 있습니다" in page
    assert BODY not in page and "일부 수집 실패" not in page

    indices = _section(page, "indices")
    assert _cells(_row_of(indices, "KOSPI")) == ["110.00", "+1.85%"]
    assert _cells(_row_of(indices, "KOSDAQ")) == ["900.00", "0.00%"]
    flows = _section(page, "flows")
    assert "억 원" in flows
    assert _cells(_row_of(flows, "KOSPI")) == ["+3,210", "-1,150", "-2,060"]
    assert "KOSDAQ" not in flows  # 그 날짜의 수급이 없는 지수는 없다

    leaders = _section(page, "leaders")
    row = _row(leaders, "조선")
    assert _cells(row) == ["1", "+18.00%", "+45.00%"]
    assert f'href="/sectors/{ship}"' in row and '<span class="badge">유지 12일</span>' in row
    assert '<a href="/symbols/KR/000010">예시조선</a> <span class="up">+32.00%</span>' in row
    assert "이탈: 2차전지" in leaders and 'href="/sectors?market=KR"' in leaders

    strong = _section(page, "strong")
    assert re.findall(r">([^<]*)</a>", strong) == ["로봇", "조선"]  # 등락률이 높은 순
    assert '<span class="badge new">주도</span>' in _row(strong, "조선")
    assert "주도</span>" not in _row(strong, "로봇") and f'href="/sectors/{robot}"' in strong
    assert "2차전지" not in strong  # 오르지 않은 그룹은 없다

    macro = _section(page, "macro")
    assert _cells(_row_of(macro, "원/달러")) == ["1,385.20", "-0.31%"]
    assert "기준" not in _row_of(macro, "원/달러")
    assert '<span class="sub">26/12/23 기준</span>' in _row_of(macro, "WTI")

    events = _section(page, "events")
    assert "26/12/31 (목)" in events and "연말 휴장" in events and "국장" in events
    assert "7일 이내" in events and "26/12/28 기준" in events
    for hidden in ("기준일 앞 이벤트", "보통 이벤트", "기간 밖 이벤트"):
        assert hidden not in page

    ai = _section(page, "ai")
    assert "외국인 매수가 이어지며 KOSPI가 올랐다." in ai
    assert "AI가 쓴 문장입니다. 사실은 기사에서 확인하세요" in ai and "AI 요약 없음" not in ai

    quotes = _section(page, "quotes")
    # 그 날짜의 일봉이 있는 관심종목만, 등락률이 높은 순으로 싣는다
    assert re.findall(r'href="/symbols/KR/(\d+)"', quotes) == ["000010", "069500", "000020"]
    assert _cells(_row(quotes, "예시조선")) == ["412,500", "+3.13%"]
    assert "3종목" in quotes and "늦은종목" not in quotes

    disclosures = _section(page, "disclosures")
    assert "단일판매·공급계약체결" in disclosures and 'href="/symbols/KR/000010"' in disclosures
    assert "전날 공시" not in page and "다음 날 공시" not in page

    news = _section(page, "news")
    assert '<b class="up">호재</b>' in news and "대형 수주 소식이 전해졌다." in news
    assert '<b class="down">악재</b>' in news and "신작 출시가 미뤄졌다." in news
    assert "전날 요약" not in page
    assert 'id="earnings"' not in page  # 실적 발표는 미장만 있다
    assert "2026-" not in _visible(page) and not EMOJI.search(page)


def _row_of(html: str, name: str) -> str:
    """표에서 첫 칸이 그 이름으로 시작하는 줄."""
    row = re.search(rf"<tr>\s*<td>{re.escape(name)}.*?</tr>", html, re.DOTALL)
    assert row is not None, f"{name} 줄이 없습니다"
    return row.group(0)


def test_briefing_us_has_earnings_and_no_flows(app: FastAPI, client: TestClient) -> None:
    _add_briefing(app, market=Market.US)
    _add_bars(app, "SPX", [(5900.0, 0), (5950.0, 0)])
    _add_symbol(app, Market.US, "AAPL", "Apple")
    _add_symbol(app, Market.US, "MSFT", "Microsoft")
    _add_symbol(app, Market.US, "NVDA", "NVIDIA")
    _add_bars(app, "AAPL", [(250.0, 10), (255.0, 10)])
    # 실적 발표도 브리핑을 만든 날(12월 28일)부터 7일 뒤까지다
    _add_earnings(app, "AAPL", dt.date(2026, 12, 27))  # 기준일 앞
    _add_earnings(app, "MSFT", dt.date(2026, 12, 30), note="장 마감 뒤")
    _add_earnings(app, "NVDA", dt.date(2027, 1, 5))  # 기간 밖

    response = client.get("/briefing?market=US")

    assert response.status_code == 200
    page = response.text
    assert '<a href="/briefing?market=US" class="active">미장</a>' in page
    assert _cells(_row_of(_section(page, "indices"), "S&amp;P 500")) == ["5,950.00", "+0.85%"]
    # 그 날짜의 일봉이 없는 지수는 값을 비운다
    assert _cells(_row_of(_section(page, "indices"), "나스닥")) == ["-", "-"]
    assert 'id="flows"' not in page and "수급" not in page
    earnings = _section(page, "earnings")
    assert "26/12/30 (수)" in earnings and "Microsoft" in earnings and "장 마감 뒤" in earnings
    assert "Apple" not in earnings and "NVIDIA" not in earnings
    assert "26/12/28 기준" in earnings
    assert _cells(_row(_section(page, "quotes"), "Apple")) == ["255.00", "+2.00%"]
    # 재료가 없는 구역: 문구를 적는 것과 빼는 것
    assert "주도 섹터 없음" in _section(page, "leaders")
    assert "강세 섹터 없음" in _section(page, "strong")
    assert "AI 요약 없음" in _section(page, "ai")
    assert "AI가 쓴 문장입니다" not in page
    for section_id in ("events", "disclosures", "news"):
        assert f'id="{section_id}"' not in page
    assert BODY not in page
    assert "2026-" not in _visible(page) and not EMOJI.search(page)


def test_briefing_kr_without_materials_keeps_fixed_sections(
    app: FastAPI, client: TestClient
) -> None:
    _add_briefing(app)

    page = client.get("/briefing").text

    assert "수급 없음" in _section(page, "flows")
    assert "이 날짜의 일봉이 있는 관심종목이 없습니다" in _section(page, "quotes")
    assert _cells(_row_of(_section(page, "indices"), "KOSPI")) == ["-", "-"]
    for section_id in ("events", "earnings", "disclosures", "news"):
        assert f'id="{section_id}"' not in page
