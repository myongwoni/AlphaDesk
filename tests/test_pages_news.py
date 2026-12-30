"""종목 상세의 뉴스와 AI 요약, 종목 상세와 대시보드의 실적 발표일, 대시보드의 뉴스 수."""

import datetime as dt
import re

from fastapi import FastAPI
from fastapi.testclient import TestClient

from alpha_desk.domain import EventCategory, Importance, Market, Region, Sentiment, SymbolKind
from alpha_desk.models import Event, News, NewsSummary
from tests.test_pages import KST_22, KST_23, KST_24, _add_symbol, _cells, _section, _symbol_id
from tests.test_pages import _fix_time as fix_time

TODAY = dt.date(2026, 12, 24)  # `_fix_time`이 정하는 한국 날짜
AI_NOTE = "AI가 쓴 문장입니다. 사실은 기사에서 확인하세요"
EMPTY_NOTE = "아직 수집된 자료가 없습니다"


def _add_news(
    app: FastAPI,
    code: str,
    title: str,
    published_at: dt.datetime,
    url: str | None = None,
    publisher: str = "예시일보",
) -> None:
    with app.state.session_factory() as session:
        session.add(
            News(
                symbol_id=_symbol_id(app, code),
                url=url or f"https://news.example.com/{code}/{title}",
                title=title,
                publisher=publisher,
                published_at=published_at,
                snippet="",
                collected_at=published_at,
            )
        )
        session.commit()


def _add_summary(
    app: FastAPI, code: str, date: dt.date, summary: str, sentiment: str = Sentiment.POSITIVE
) -> None:
    with app.state.session_factory() as session:
        session.add(
            NewsSummary(
                symbol_id=_symbol_id(app, code),
                date=date,
                summary=summary,
                sentiment=sentiment,
                model="gemini-helium",
            )
        )
        session.commit()


def _add_earnings(
    app: FastAPI, code: str, date: dt.date, note: str | None = None, is_active: bool = True
) -> None:
    with app.state.session_factory() as session:
        session.add(
            Event(
                source="finnhub",
                source_id=f"{code}:{date}",
                date=date,
                region=Region.US,
                category=EventCategory.EARNINGS,
                importance=Importance.HIGH,
                title=f"{code} 실적 발표",
                symbol_id=_symbol_id(app, code),
                note=note,
                is_active=is_active,
            )
        )
        session.commit()


def _news_rows(page: str) -> list[tuple[str, str, str]]:
    """종목 상세 뉴스의 줄마다 `(게시일, 제목, 언론사)`."""
    return re.findall(
        r"<li><time>([^<]*)</time><(?:a|span)[^>]*>([^<]*)</(?:a|span)>"
        r'<span class="meta">([^<]*)</span></li>',
        _section(page, "news"),
    )


def _name_cell(page: str, name: str) -> str:
    """대시보드 관심종목 표에서 그 종목 줄의 이름 칸."""
    cell = re.search(rf"<td[^>]*><a[^>]*>{name}</a>.*?</td>", page, re.DOTALL)
    assert cell is not None, f"{name} 줄이 없습니다"
    return cell.group(0)


def test_symbol_page_news_shows_latest_summary_and_twenty_news(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    for index in range(21):
        _add_news(app, "000010", f"기사{index:02d}", KST_22 + dt.timedelta(hours=index))
    # 한국시간으로 자정이 지난 기사는 다음 날로 적는다(UTC 23일 15:00은 한국 24일 00:00)
    _add_news(app, "000010", "자정기사", KST_24)
    _add_summary(app, "000010", dt.date(2026, 12, 22), "지난 요약", Sentiment.NEGATIVE)
    _add_summary(app, "000010", dt.date(2026, 12, 23), "수주가 늘었다는 보도가 이어졌다")
    page = client.get("/symbols/KR/000010").text
    section = _section(page, "news")
    rows = _news_rows(page)
    assert len(rows) == 20 and "최근 20건" in section
    assert rows[0] == ("26/12/24", "자정기사", "예시일보")
    assert rows[1] == ("26/12/22", "기사20", "예시일보")
    assert "기사01" not in section  # 21번째와 22번째는 싣지 않는다
    assert section.count('target="_blank" rel="noopener noreferrer"') == 20
    # 요약은 가장 최근 것 하나이고 뉴스 목록보다 위에 있다
    assert "수주가 늘었다는 보도가 이어졌다" in section and "지난 요약" not in section
    head = re.sub(r"<[^>]+>", "", section.split('class="ai-head">')[1].split("</div>")[0])
    assert head == "AI 요약 · 26/12/23 · gemini-helium · 호재"
    assert section.count(AI_NOTE) == 1 and EMPTY_NOTE not in section
    assert section.index("AI 요약") < section.index(AI_NOTE) < section.index("<li>")
    # 공시 구역 아래에 둔다
    assert page.index('id="disclosures"') < page.index('id="news"')


def test_symbol_page_news_sentiment_text_and_color(app: FastAPI, client: TestClient) -> None:
    cases = [
        (Sentiment.POSITIVE, '<b class="up">호재</b>'),
        (Sentiment.NEGATIVE, '<b class="down">악재</b>'),
        (Sentiment.NEUTRAL, '<b class="flat">중립</b>'),
    ]
    for index, (sentiment, mark) in enumerate(cases):
        code = f"00001{index}"
        _add_symbol(app, Market.KR, code, f"종목{index}")
        _add_summary(app, code, TODAY, "요약 문장", sentiment)
        section = _section(client.get(f"/symbols/KR/{code}").text, "news")
        assert mark in section
        assert sum(word in section for word in ("호재", "악재", "중립")) == 1
    # 모르는 분위기는 적지 않는다
    _add_symbol(app, Market.KR, "000020", "모름")
    _add_summary(app, "000020", TODAY, "요약 문장", "mixed")
    section = _section(client.get("/symbols/KR/000020").text, "news")
    assert "요약 문장" in section and "mixed" not in section
    assert not any(word in section for word in ("호재", "악재", "중립"))


def test_symbol_page_news_with_only_summary_or_only_news(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "000010", "요약만")
    _add_summary(app, "000010", TODAY, "요약 문장")
    section = _section(client.get("/symbols/KR/000010").text, "news")
    assert AI_NOTE in section and "<li>" not in section and "최근" not in section
    assert EMPTY_NOTE not in section
    _add_symbol(app, Market.US, "AAPL", "Apple")
    _add_news(app, "AAPL", "Apple ships", KST_24, publisher="")
    page = client.get("/symbols/US/AAPL").text
    section = _section(page, "news")
    # 요약이 없으면 AI 표시와 안내도 없다. 언론사가 없으면 `-`다
    assert "AI" not in section and 'class="ai"' not in section
    assert _news_rows(page) == [("26/12/24", "Apple ships", "-")] and "최근 1건" in section
    _add_symbol(app, Market.KR, "000020", "둘다없음")
    section = _section(client.get("/symbols/KR/000020").text, "news")
    assert EMPTY_NOTE in section and "AI" not in section and "<li>" not in section


def test_symbol_page_news_escapes_text_and_does_not_link_unsafe_url(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "예시조선")
    _add_news(app, "000010", "<script>alert(1)</script>", KST_24, publisher="<b>언론</b>")
    _add_news(app, "000010", "위험한주소", KST_24, url="javascript:alert(1)")
    _add_news(app, "000010", "상대주소", KST_24, url="/admin/collect")
    _add_news(app, "000010", "따옴표", KST_24, url='https://example.com/"onclick="x')
    _add_summary(app, "000010", TODAY, "<img src=x onerror=alert(1)>")
    section = _section(client.get("/symbols/KR/000010").text, "news")
    assert "<script>" not in section and "&lt;script&gt;alert(1)&lt;/script&gt;" in section
    assert "<b>언론</b>" not in section and "&lt;b&gt;언론&lt;/b&gt;" in section
    assert "<img" not in section and "&lt;img src=x onerror=alert(1)&gt;" in section
    # http(s)가 아닌 주소는 글자만 보여 준다
    assert "javascript:" not in section and "<span>위험한주소</span>" in section
    assert "/admin/collect" not in section and "<span>상대주소</span>" in section
    assert section.count("<a ") == 2 and '"onclick="' not in section


def test_symbol_page_news_only_for_watched_stocks(app: FastAPI, client: TestClient) -> None:
    _add_symbol(app, Market.KR, "069500", "예시ETF", kind=SymbolKind.ETF)
    _add_symbol(app, Market.KR, "000010", "관심아님", is_watch=False)
    _add_symbol(app, Market.US, "QQQ", "미국ETF", kind=SymbolKind.ETF)
    _add_earnings(app, "QQQ", TODAY)
    for market, code in (("KR", "069500"), ("KR", "000010"), ("US", "QQQ")):
        # 행이 있어도 구역을 두지 않는다
        _add_news(app, code, "기사제목", KST_24)
        _add_summary(app, code, TODAY, "요약 문장")
        page = client.get(f"/symbols/{market}/{code}").text
        assert 'id="news"' not in page and "뉴스" not in page
        assert "기사제목" not in page and "요약 문장" not in page and "AI" not in page
        assert "실적" not in page


def test_symbol_page_next_earnings_beside_title(app: FastAPI, client: TestClient) -> None:
    fix_time(app)
    _add_symbol(app, Market.US, "AAPL", "Apple")
    path = "/symbols/US/AAPL"
    assert "다음 실적 발표" not in client.get(path).text
    # 지난 것과 꺼진 것은 쓰지 않는다
    _add_earnings(app, "AAPL", TODAY - dt.timedelta(days=1))
    _add_earnings(app, "AAPL", TODAY + dt.timedelta(days=3), is_active=False)
    assert "다음 실적 발표" not in client.get(path).text
    _add_earnings(app, "AAPL", dt.date(2027, 4, 27))
    _add_earnings(app, "AAPL", dt.date(2027, 1, 27), note="장 마감 뒤")
    section = _section(client.get(path).text, "earnings")
    # 가장 이른 것 하나를 제목 옆에 적는다. 12월 24일에서 1월 27일은 34일 뒤다
    title = section.split("<h2>")[1].split("</h2>")[0]
    assert "다음 실적 발표 27/01/27 (34일 뒤) · 장 마감 뒤" in title
    assert section.count("다음 실적 발표") == 1 and "27/04/27" not in section
    # 발표 시점이 없으면 날짜와 남은 일수만 적고, 오늘이면 `오늘`이다
    _add_earnings(app, "AAPL", TODAY)
    section = _section(client.get(path).text, "earnings")
    assert ">다음 실적 발표 26/12/24 (오늘)<" in section
    # 한국 날짜가 하루 넘어가면 오늘 것은 지난 것이 된다
    fix_time(app, dt.datetime(2026, 12, 24, 15, 0, tzinfo=dt.UTC))
    assert "27/01/27 (33일 뒤)" in _section(client.get(path).text, "earnings")


def test_symbol_page_kr_stock_has_no_next_earnings(app: FastAPI, client: TestClient) -> None:
    fix_time(app)
    _add_symbol(app, Market.KR, "000010", "예시조선")
    _add_earnings(app, "000010", TODAY + dt.timedelta(days=3))
    assert "다음 실적 발표" not in client.get("/symbols/KR/000010").text


def test_dashboard_news_count_many_zero_and_dash(app: FastAPI, client: TestClient) -> None:
    fix_time(app)
    second = dt.timedelta(seconds=1)
    _add_symbol(app, Market.KR, "000010", "뉴스셋")
    _add_news(app, "000010", "그제", KST_23 - second)  # 한국시간 22일 23:59:59
    _add_news(app, "000010", "어제", KST_23)
    _add_news(app, "000010", "오늘", KST_24)
    _add_news(app, "000010", "오늘끝", KST_24 + dt.timedelta(days=1) - second)
    _add_news(app, "000010", "내일", KST_24 + dt.timedelta(days=1))
    _add_symbol(app, Market.KR, "000020", "뉴스없음")
    _add_symbol(app, Market.KR, "069500", "예시ETF", kind=SymbolKind.ETF)
    _add_news(app, "069500", "ETF기사", KST_24)  # 주식이 아닌 종목은 행이 있어도 세지 않는다
    page = client.get("/").text
    assert _cells(page, "뉴스셋")[5:] == ["0", "3"]
    assert _cells(page, "뉴스없음")[5:] == ["0", "0"]
    assert _cells(page, "예시ETF")[5:] == ["-", "-"]
    # 정렬 값은 숫자이고 0건은 흐리게 적는다
    assert '<td class="num" data-sort="3">3</td>' in page
    # 국장에는 실적 표시를 붙이지 않는다
    _add_earnings(app, "000010", TODAY)
    assert "실적" not in client.get("/").text


def test_dashboard_news_count_us_market(app: FastAPI, client: TestClient) -> None:
    fix_time(app)
    _add_symbol(app, Market.US, "AAPL", "Apple")
    _add_news(app, "AAPL", "Yesterday", KST_23 + dt.timedelta(hours=6))
    _add_news(app, "AAPL", "Old", KST_22 + dt.timedelta(hours=6))
    assert _cells(client.get("/?market=US").text, "Apple")[3:] == ["0", "1"]


def test_dashboard_marks_earnings_within_seven_days(app: FastAPI, client: TestClient) -> None:
    fix_time(app)
    for code, days in (("TDY", 0), ("D3", 3), ("D7", 7), ("D8", 8)):
        _add_symbol(app, Market.US, code, f"종목{code}")
        _add_earnings(app, code, TODAY + dt.timedelta(days=days))
    _add_symbol(app, Market.US, "PAST", "종목PAST")
    _add_earnings(app, "PAST", TODAY - dt.timedelta(days=1))
    _add_symbol(app, Market.US, "OFF", "종목OFF")
    _add_earnings(app, "OFF", TODAY + dt.timedelta(days=1), is_active=False)
    _add_symbol(app, Market.US, "NONE", "종목NONE")
    page = client.get("/?market=US").text
    assert '<span class="badge new">실적 오늘</span>' in _name_cell(page, "종목TDY")
    assert '<span class="badge new">실적 3일 뒤</span>' in _name_cell(page, "종목D3")
    assert '<span class="badge new">실적 7일 뒤</span>' in _name_cell(page, "종목D7")
    for name in ("종목D8", "종목PAST", "종목OFF", "종목NONE"):
        assert "실적" not in _name_cell(page, name)
    assert page.count("실적 ") == 3
    # 표시가 붙어도 숫자 칸은 그대로다
    assert _cells(page, "종목TDY") == ["-", "-", "-", "0", "0"]
    # 남은 일수는 한국 날짜로 센다. 한국시간 25일 00시가 되면 하루씩 줄고 8일 뒤가 7일 뒤가 된다
    fix_time(app, dt.datetime(2026, 12, 24, 15, 0, tzinfo=dt.UTC))
    page = client.get("/?market=US").text
    assert "실적" not in _name_cell(page, "종목TDY")
    assert "실적 2일 뒤" in _name_cell(page, "종목D3")
    assert "실적 7일 뒤" in _name_cell(page, "종목D8")
