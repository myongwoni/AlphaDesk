"""거시지표 화면, 지표 값 JSON, 대시보드의 거시지표 구역."""

import datetime as dt
import re
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from alpha_desk import queries, settings, web
from alpha_desk.models import Event, MacroSeries, MacroValue

NOW = dt.datetime(2026, 12, 24, 1, 0, tzinfo=dt.UTC)  # 한국시간 12월 24일 10시
TODAY = dt.date(2026, 12, 24)
STATIC = Path(web.__file__).parent / "static"
# 미국 소비자물가 지수. 전년 대비는 2026년 10월 3.00%, 11월 3.73%이고 9월은 낼 수 없다
CPI_VALUES = {
    dt.date(2025, 10, 1): 300.0,
    dt.date(2025, 11, 1): 300.0,
    dt.date(2026, 9, 1): 308.0,
    dt.date(2026, 10, 1): 309.0,
    dt.date(2026, 11, 1): 311.19,
}


def _fix_time(app: FastAPI, now: dt.datetime = NOW) -> None:
    app.dependency_overrides[web.current_time] = lambda: now


def _add_values(app: FastAPI, code: str, values: dict[dt.date, float]) -> None:
    with app.state.session_factory() as session:
        series_id = session.scalars(select(MacroSeries.id).where(MacroSeries.code == code)).one()
        session.add_all(
            MacroValue(series_id=series_id, date=date, value=value)
            for date, value in values.items()
        )
        session.commit()


def _add_event(app: FastAPI, date: dt.date, title: str, **values: object) -> None:
    fields: dict[str, object] = {
        "source": "fred",
        "source_id": f"{title}:{date.isoformat()}",
        "region": "US",
        "category": "data",
        "importance": "normal",
        **values,
    }
    with app.state.session_factory() as session:
        session.add(Event(date=date, title=title, **fields))
        session.commit()


def _card(page: str, code: str) -> str:
    """거시지표 화면에서 그 지표 카드의 HTML."""
    assert f'data-code="{code}"' in page, f"{code} 카드가 없습니다"
    return page.split(f'data-code="{code}"')[1].split("</section>")[0]


def _section(page: str, section_id: str) -> str:
    assert f'id="{section_id}"' in page, f"{section_id} 구역이 없습니다"
    return page.split(f'id="{section_id}"')[1].split("</section>")[0]


def _text(html: str) -> str:
    """태그를 떼고 공백을 한 칸으로 줄인 글자."""
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def _rows(section: str) -> list[str]:
    """표의 본문 줄마다 글자."""
    body = section.split("<tbody>")[1].split("</tbody>")[0]
    return [_text(row) for row in re.findall(r"<tr.*?</tr>", body, re.DOTALL)]


def _count_statements(app: FastAPI, call: Callable[[], object]) -> int:
    """`call`을 하는 동안 DB에 보낸 문장의 수."""
    engine = app.state.session_factory.kw["bind"]
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_rest: object) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        call()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return len(statements)


# --- 카드 ---


def test_macro_page_cards_show_value_change_unit_and_date(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    _add_values(app, "USD_KRW", {dt.date(2026, 12, 23): 1389.5, dt.date(2026, 12, 24): 1385.2})
    _add_values(app, "KR_BOND_3Y", {dt.date(2026, 12, 23): 2.83, dt.date(2026, 12, 24): 2.85})
    _add_values(app, "DXY", {dt.date(2026, 12, 22): 103.0, dt.date(2026, 12, 23): 103.0})
    response = client.get("/macro")
    assert response.status_code == 200
    page = response.text
    won = _card(page, "USD_KRW")
    assert "원/달러" in won and "1,385.20<small>원</small>" in won
    assert '<div class="chg down">-0.31%</div>' in won  # 금리가 아니면 등락률이다
    assert "26/12/24 · ecos" in won
    assert 'data-src="/api/macro/USD_KRW"' in won
    bond = _card(page, "KR_BOND_3Y")
    assert "2.85<small>%</small>" in bond
    assert '<div class="chg up">+0.02%p</div>' in bond  # 금리는 차이를 %p로 적는다
    dollar = _card(page, "DXY")
    assert "103.00" in dollar and "<small>" not in dollar  # 단위가 `-`이면 적지 않는다
    assert '<div class="chg flat">0.00%</div>' in dollar
    assert "26/12/23 · yahoo" in dollar


def test_macro_page_shows_active_series_in_sort_order(app: FastAPI, client: TestClient) -> None:
    with app.state.session_factory() as session:
        by_code = {series.code: series for series in session.scalars(select(MacroSeries))}
        by_code["VIX"].is_active = False
        by_code["GOLD"].sort_order = -1  # 맨 앞으로
        session.commit()
    page = client.get("/macro").text
    codes = re.findall(r'data-code="([^"]+)"', page)
    assert codes[0] == "GOLD" and "VIX" not in codes and len(codes) == 9
    assert codes[1:3] == ["KR_BASE_RATE", "KR_BOND_3Y"]


def test_macro_page_series_without_values_shows_dash_and_no_chart(
    app: FastAPI, client: TestClient
) -> None:
    _fix_time(app)
    _add_values(app, "WTI", {dt.date(2026, 12, 23): 71.2})
    page = client.get("/macro").text
    gold = _card(page, "GOLD")
    assert '<div class="value">-</div>' in gold and "자료 없음" in gold
    assert "data-src" not in gold and "/api/macro/GOLD" not in page
    # 값이 하나뿐이면 변화를 낼 수 없다
    oil = _card(page, "WTI")
    assert "71.20<small>달러</small>" in oil and '<div class="chg flat">-</div>' in oil
    assert 'data-src="/api/macro/WTI"' in oil


def test_macro_page_yoy_series_shows_percent_from_index(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    _add_values(
        app,
        "US_CPI",
        {
            dt.date(2025, 10, 1): 300.0,
            dt.date(2025, 11, 1): 300.0,
            dt.date(2026, 9, 1): 308.0,  # 2025년 9월 값이 없어 이 달은 비운다
            dt.date(2026, 10, 1): 309.0,  # 3.00
            dt.date(2026, 11, 1): 311.19,  # 3.73
        },
    )
    cpi = _card(client.get("/macro").text, "US_CPI")
    assert "3.73<small>% 전년 대비</small>" in cpi
    assert '<div class="chg up">+0.73%p</div>' in cpi  # 직전 달의 계산값(3.00)과의 차이
    assert "26/11 · fred" in cpi and "월간" in cpi
    assert "311.19" not in cpi  # 지수는 보이지 않는다
    # 차트도 계산값으로 그린다. 12개월 전 값이 없는 달은 빠진다
    points = client.get("/api/macro/US_CPI").json()["points"]
    assert points == [
        {"time": "2026-10-01", "value": 3.0},
        {"time": "2026-11-01", "value": 3.73},
    ]


def test_macro_points_yoy_skips_months_without_base(app: FastAPI) -> None:
    _add_values(
        app,
        "US_CPI",
        {
            dt.date(2025, 1, 1): 0.0,  # 0은 나눌 수 없어 없는 것으로 본다
            dt.date(2025, 2, 1): 200.0,
            dt.date(2026, 1, 1): 210.0,
            dt.date(2026, 2, 1): 201.0,
            dt.date(2026, 3, 1): 202.0,
        },
    )
    with app.state.session_factory() as session:
        series = [item for item in queries.macro_series(session) if item.code == "US_CPI"]
        points = queries.macro_points(session, series)[series[0].id]
        stat = queries.macro_stats(series, {series[0].id: points})[0]
    assert points == [queries.MacroPoint(dt.date(2026, 2, 1), 0.5)]
    assert (stat.value, stat.change, stat.in_points) == (0.5, None, True)


def test_macro_stats_change_units(app: FastAPI) -> None:
    days = [dt.date(2026, 12, 23), dt.date(2026, 12, 24)]
    _add_values(app, "US_FED_RATE", dict(zip(days, [4.5, 4.25], strict=True)))
    _add_values(app, "GOLD", dict(zip(days, [2000.0, 2050.0], strict=True)))
    _add_values(app, "VIX", dict(zip(days, [0.0, 15.0], strict=True)))
    _add_values(app, "DXY", dict(zip(days, [-37.63, 10.0], strict=True)))
    with app.state.session_factory() as session:
        series = queries.macro_series(session)
        stats = {
            stat.series.code: stat
            for stat in queries.macro_stats(series, queries.macro_points(session, series))
        }
    assert (stats["US_FED_RATE"].change, stats["US_FED_RATE"].in_points) == (-0.25, True)
    assert stats["GOLD"].in_points is False and round(stats["GOLD"].change or 0, 6) == 2.5
    assert stats["VIX"].value == 15.0 and stats["VIX"].change is None  # 직전 값이 0이다
    assert stats["DXY"].value == 10.0 and stats["DXY"].change is None  # 직전 값이 음수다
    assert stats["WTI"].value is None and stats["WTI"].date is None
    assert web.format_macro_change(stats["US_FED_RATE"]) == "-0.25%p"
    assert web.format_macro_change(stats["GOLD"]) == "+2.50%"
    assert web.format_macro_change(stats["VIX"]) == "-"
    assert web.format_macro_value(1385.2) == "1,385.20" and web.format_macro_value(None) == "-"


def test_macro_page_loads_chart_library_and_menu(client: TestClient) -> None:
    page = client.get("/macro").text
    assert '<a href="/macro" class="active">거시지표</a>' in page
    assert "lightweight-charts@5.4.0" in page and 'integrity="sha384-' in page
    assert '<script src="/static/chart.js"></script>' in page
    assert 'id="period"' in page and 'data-value="1"' in page and 'data-value="5"' in page
    assert '<a href="/macro">거시지표</a>' in client.get("/").text
    script = (STATIC / "chart.js").read_text(encoding="utf-8")
    # 5.x의 마커 API를 쓴다(4.x의 `series.setMarkers`가 아니다)
    assert "createSeriesMarkers(line" in script and "line.setMarkers" not in script
    assert "IntersectionObserver" in script and "[data-macro]" in script


# --- 이벤트 구역 ---


def test_macro_page_upcoming_events_range_star_and_days_left(
    app: FastAPI, client: TestClient
) -> None:
    _fix_time(app)
    _add_event(
        app,
        TODAY,
        "오늘 발표",
        importance="high",
        note="한국시간 22:30",
        related=["US_CPI", "US_BOND_10Y"],
    )
    _add_event(app, dt.date(2026, 12, 27), "사흘 뒤", region="KR", category="market")
    _add_event(app, TODAY + dt.timedelta(days=60), "마지막 날", source="manual", category="policy")
    _add_event(app, TODAY + dt.timedelta(days=61), "범위 밖")
    _add_event(app, dt.date(2026, 12, 28), "꺼진 것", is_active=False)
    _add_event(app, dt.date(2026, 12, 29), "실적 발표", category="earnings", source="finnhub")
    section = _section(client.get("/macro").text, "upcoming-events")
    assert "60일 이내" in section
    assert _rows(section) == [
        "26/12/24 (목) 오늘 미국 지표 발표 ★ 오늘 발표 한국시간 22:30 "
        "미국 소비자물가 · 미국 국채 10년",
        "26/12/27 (일) D-3 한국 시장 일정 사흘 뒤 - -",
        "27/02/22 (월) D-60 미국 통화정책 마지막 날 - -",
    ]
    assert section.count("★") == 2  # 핵심 이벤트 한 줄과 아래 설명


def test_macro_page_past_events_range_order_and_impact(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    _add_values(app, "US_BOND_10Y", {dt.date(2026, 12, 21): 4.10, dt.date(2026, 12, 22): 4.05})
    # 이벤트 날에 값이 없으면 그 뒤의 첫 값을 쓴다
    _add_values(app, "DXY", {dt.date(2026, 12, 21): 100.0, dt.date(2026, 12, 23): 101.0})
    _add_event(
        app,
        dt.date(2026, 12, 22),
        "지난 핵심",
        importance="high",
        related=["US_BOND_10Y", "DXY", "GOLD", "NO_SUCH"],
    )
    _add_event(app, dt.date(2026, 12, 23), "어제")
    _add_event(app, TODAY - dt.timedelta(days=30), "첫 날", related=["US_BOND_10Y"])
    _add_event(app, TODAY - dt.timedelta(days=31), "범위 밖")
    _add_event(app, dt.date(2026, 12, 20), "꺼진 것", is_active=False)
    _add_event(app, TODAY, "오늘 것")
    section = _section(client.get("/macro").text, "past-events")
    assert "최근 30일" in section
    items = [_text(item) for item in re.findall(r"<li>.*?</li>", section, re.DOTALL)]
    assert items == [
        "26/12/23 (수) 어제 관련 지표 없음",
        # 값이 없는 지표(금 현물)는 `-`이고, 없는 지표 코드는 뺀다
        "26/12/22 (화) ★ 지난 핵심 미국 국채 10년 -0.05%p · 달러 인덱스 +1.00% · 금 현물 -",
        # 이벤트 날 이후의 첫 값(12/21)에 직전 값이 없어 변화를 낼 수 없다
        "26/11/24 (화) 첫 날 미국 국채 10년 -",
    ]
    assert '<span class="down">-0.05%p</span>' in section
    assert '<span class="up">+1.00%</span>' in section
    assert "오늘 것" not in section  # 오늘 것은 다가오는 쪽에 있다


def test_macro_page_monthly_impact_uses_the_month_the_release_covers(
    app: FastAPI, client: TestClient
) -> None:
    _fix_time(app)
    _add_values(app, "US_CPI", CPI_VALUES)
    # 12월 10일의 발표가 내놓는 값은 11월 1일 자다. 10월 값과의 전년 대비 차이를 적는다
    _add_event(app, dt.date(2026, 12, 10), "소비자물가", related=["US_CPI"])
    # 11월 발표는 10월 값을 가리키지만 9월의 계산값이 없어 변화를 낼 수 없다
    _add_event(app, dt.date(2026, 11, 25), "지난달 발표", related=["US_CPI"])
    section = _section(client.get("/macro").text, "past-events")
    items = [_text(item) for item in re.findall(r"<li>.*?</li>", section, re.DOTALL)]
    assert items == [
        "26/12/10 (목) 소비자물가 미국 소비자물가 +0.73%p",
        "26/11/25 (수) 지난달 발표 미국 소비자물가 -",
    ]
    assert "발표가 다룬 달" in section
    # 1월 발표가 다루는 12월 값이 아직 없으면 `-`다(11월 값을 대신 쓰지 않는다)
    _fix_time(app, dt.datetime(2027, 1, 20, 1, 0, tzinfo=dt.UTC))
    _add_event(app, dt.date(2027, 1, 13), "1월 발표", related=["US_CPI"])
    section = _section(client.get("/macro").text, "past-events")
    assert "1월 발표 미국 소비자물가 -" in _text(section)


def test_macro_impacts_monthly_gap_and_daily_limit(app: FastAPI) -> None:
    with app.state.session_factory() as session:
        by_code = {series.code: series for series in queries.macro_series(session)}
    cpi, dollar = by_code["US_CPI"], by_code["DXY"]
    points = {
        # 10월 값이 빠졌다. 11월 값은 보이지만 두 달 전과 견준 변화는 내지 않는다
        cpi.id: [
            queries.MacroPoint(dt.date(2026, 9, 1), 2.9),
            queries.MacroPoint(dt.date(2026, 11, 1), 3.2),
        ],
        dollar.id: [
            queries.MacroPoint(dt.date(2026, 12, 1), 100.0),
            queries.MacroPoint(dt.date(2026, 12, 16), 101.0),
        ],
    }

    def impact(date: dt.date, code: str) -> queries.MacroStat:
        event = Event(date=date, related=[code])
        return queries.macro_impacts(event, by_code, points)[0]

    gap = impact(dt.date(2026, 12, 10), "US_CPI")
    assert (gap.date, gap.value, gap.change) == (dt.date(2026, 11, 1), 3.2, None)
    # 일별 지표는 이벤트 날짜에서 7일 안의 첫 값만 쓴다
    inside = impact(dt.date(2026, 12, 9), "DXY")
    assert (inside.date, round(inside.change or 0, 6)) == (dt.date(2026, 12, 16), 1.0)
    outside = impact(dt.date(2026, 12, 8), "DXY")
    assert (outside.date, outside.value, outside.change) == (None, None, None)
    assert queries.macro_event_date(dollar, points[dollar.id], dt.date(2026, 12, 8)) is None
    assert queries.macro_event_date(dollar, points[dollar.id], dt.date(2026, 12, 17)) is None
    assert queries.macro_event_date(cpi, points[cpi.id], dt.date(2026, 10, 31)) == dt.date(
        2026, 9, 1
    )
    assert queries.macro_event_date(cpi, points[cpi.id], dt.date(2026, 11, 1)) is None


def test_macro_page_event_ranges_follow_settings(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    with app.state.session_factory() as session:
        settings.put(session, "event.upcoming_days", 3)
        settings.put(session, "event.past_days", 2)
        session.commit()
    _add_event(app, TODAY + dt.timedelta(days=3), "앞 안쪽")
    _add_event(app, TODAY + dt.timedelta(days=4), "앞 바깥")
    _add_event(app, TODAY - dt.timedelta(days=2), "뒤 안쪽")
    _add_event(app, TODAY - dt.timedelta(days=3), "뒤 바깥")
    page = client.get("/macro").text
    assert "3일 이내" in page and "최근 2일" in page
    assert "앞 안쪽" in page and "뒤 안쪽" in page
    assert "앞 바깥" not in page and "뒤 바깥" not in page


def test_macro_page_today_is_korean_date(app: FastAPI, client: TestClient) -> None:
    # UTC로는 12월 23일이지만 한국은 24일 0시 30분이다
    _fix_time(app, dt.datetime(2026, 12, 23, 15, 30, tzinfo=dt.UTC))
    _add_event(app, TODAY, "한국 오늘")
    _add_event(app, dt.date(2026, 12, 23), "한국 어제")
    page = client.get("/macro").text
    assert "한국 오늘" in _section(page, "upcoming-events")
    assert "한국 어제" in _section(page, "past-events")


def test_macro_page_without_events_shows_notes(client: TestClient) -> None:
    page = client.get("/macro").text
    assert "예정된 이벤트가 없습니다" in page and "지난 이벤트가 없습니다" in page
    assert 'href="/admin/events"' in page


def test_macro_page_escapes_event_text(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    _add_event(app, TODAY, "<script>alert(1)</script>", note="<b>굵게</b>")
    _add_event(app, dt.date(2026, 12, 23), "<img src=x>")
    page = client.get("/macro").text
    assert "<script>alert(1)</script>" not in page and "<b>굵게</b>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page and "&lt;b&gt;굵게&lt;/b&gt;" in page
    assert "<img src=x>" not in page and "&lt;img src=x&gt;" in page


def test_macro_page_statement_count_does_not_grow_with_rows(
    app: FastAPI, client: TestClient
) -> None:
    _fix_time(app)
    empty = _count_statements(app, lambda: client.get("/macro"))
    for index, code in enumerate(["USD_KRW", "GOLD", "WTI", "VIX", "DXY"]):
        _add_values(
            app, code, {TODAY - dt.timedelta(days=day): 100.0 + day for day in range(1, 40)}
        )
        for day in range(1, 6):
            _add_event(app, TODAY - dt.timedelta(days=day), f"지난 {index}-{day}", related=[code])
            _add_event(app, TODAY + dt.timedelta(days=day), f"다가오는 {index}-{day}")
    assert _count_statements(app, lambda: client.get("/macro")) == empty
    dashboard = _count_statements(app, lambda: client.get("/"))
    _add_values(app, "KR_BOND_3Y", {TODAY: 2.85})
    assert _count_statements(app, lambda: client.get("/")) == dashboard


# --- JSON ---


def test_macro_api_returns_backfill_range_and_related_past_events(
    app: FastAPI, client: TestClient
) -> None:
    _fix_time(app)
    start = dt.date(2021, 12, 24)  # 오늘에서 `backfill.years`(5)년 전. 수집의 처음 적재 범위다
    _add_values(
        app,
        "US_BOND_10Y",
        {
            start - dt.timedelta(days=1): 1.0,  # 그보다 오래된 값은 뺀다
            start: 1.5,
            dt.date(2026, 12, 11): 4.2,
            dt.date(2026, 12, 23): 4.12,
        },
    )
    _add_event(app, dt.date(2026, 12, 10), "소비자물가", importance="high", related=["US_BOND_10Y"])
    _add_event(app, dt.date(2026, 12, 11), "같은 값", related=["DXY", "US_BOND_10Y"])
    _add_event(app, dt.date(2026, 12, 15), "값이 먼 것", related=["US_BOND_10Y"])  # 8일 뒤가 첫 값
    _add_event(app, TODAY, "오늘", related=["US_BOND_10Y"])  # 아직 값이 없다
    _add_event(app, dt.date(2026, 12, 11), "다른 지표", related=["DXY"])
    _add_event(app, dt.date(2026, 12, 12), "관련 없음")
    _add_event(app, dt.date(2026, 12, 13), "꺼진 것", related=["US_BOND_10Y"], is_active=False)
    _add_event(app, dt.date(2026, 12, 25), "앞날", related=["US_BOND_10Y"])
    _add_event(app, start - dt.timedelta(days=1), "너무 옛날", related=["US_BOND_10Y"])
    response = client.get("/api/macro/US_BOND_10Y")
    assert response.status_code == 200
    assert response.json() == {
        "code": "US_BOND_10Y",
        "name": "미국 국채 10년",
        "unit": "%",
        "points": [
            {"time": start.isoformat(), "value": 1.5},
            {"time": "2026-12-11", "value": 4.2},
            {"time": "2026-12-23", "value": 4.12},
        ],
        # `time`은 점을 찍을 값의 날짜다. 가리키는 값이 없는 이벤트는 싣지 않는다
        "events": [
            {
                "date": "2026-12-10",
                "time": "2026-12-11",
                "title": "소비자물가",
                "importance": "high",
            },
            {
                "date": "2026-12-11",
                "time": "2026-12-11",
                "title": "같은 값",
                "importance": "normal",
            },
        ],
    }


def test_macro_api_range_follows_backfill_setting(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    with app.state.session_factory() as session:
        settings.put(session, "backfill.years", 1)
        session.commit()
    _add_values(app, "DXY", {dt.date(2025, 12, 23): 100.0, dt.date(2025, 12, 24): 101.0})
    points = client.get("/api/macro/DXY").json()["points"]
    assert points == [{"time": "2025-12-24", "value": 101.0}]


def test_macro_api_monthly_event_time_is_the_month_before(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    _add_values(app, "US_CPI", CPI_VALUES)
    related = ["US_CPI"]
    _add_event(app, dt.date(2026, 12, 10), "12월 발표", related=related)  # 11월분
    _add_event(app, dt.date(2026, 11, 13), "11월 발표", related=related)  # 10월분
    _add_event(app, dt.date(2026, 11, 30), "같은 달의 다른 이벤트", related=related)  # 10월분
    _add_event(app, dt.date(2026, 10, 14), "10월 발표", related=related)  # 9월분은 계산값이 없다
    events = client.get("/api/macro/US_CPI").json()["events"]
    assert [(item["date"], item["time"]) for item in events] == [
        ("2026-11-13", "2026-10-01"),
        ("2026-11-30", "2026-10-01"),
        ("2026-12-10", "2026-11-01"),
    ]
    # 차트는 서버가 준 `time`에 점을 찍는다(스스로 위치를 계산하지 않는다)
    script = (STATIC / "chart.js").read_text(encoding="utf-8")
    assert "event.time" in script and "event.date" not in script


def test_macro_api_without_values_and_unknown_code(app: FastAPI, client: TestClient) -> None:
    empty = client.get("/api/macro/GOLD").json()
    assert (empty["code"], empty["points"], empty["events"]) == ("GOLD", [], [])
    missing = client.get("/api/macro/NO_SUCH")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "지표를 찾지 못했습니다: NO_SUCH"}


# --- 대시보드 ---


def _macro_rows(page: str) -> list[str]:
    return _rows(_section(page, "macro"))


def test_dashboard_macro_follows_market_and_order(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    _add_values(app, "USD_KRW", {dt.date(2026, 12, 23): 1389.5, dt.date(2026, 12, 24): 1385.2})
    _add_values(app, "KR_BOND_3Y", {dt.date(2026, 12, 23): 2.83, dt.date(2026, 12, 24): 2.85})
    _add_values(app, "WTI", {dt.date(2026, 12, 23): 71.2})
    _add_values(app, "US_BOND_10Y", {dt.date(2026, 12, 22): 4.15, dt.date(2026, 12, 23): 4.12})
    kr = client.get("/").text
    assert _macro_rows(kr) == [
        "원/달러 1,385.20 -0.31% 26/12/24",
        "국고채 3년 2.85% +0.02%p 26/12/24",
        "금 현물 - - -",  # 값이 없는 지표
        "WTI 유가 71.20 - 26/12/23",
    ]
    assert '<td class="num down">-0.31%</td>' in kr and '<td class="num up">+0.02%p</td>' in kr
    assert '<a class="more" href="/macro">' in _section(kr, "macro")
    assert _macro_rows(client.get("/?market=US").text) == [
        "미국 국채 10년 4.12% -0.03%p 26/12/23",
        "달러 인덱스 - - -",
        "VIX - - -",
        "WTI 유가 71.20 - 26/12/23",
        "금 현물 - - -",
    ]


def test_dashboard_macro_follows_setting_and_skips_unknown_or_inactive(
    app: FastAPI, client: TestClient
) -> None:
    with app.state.session_factory() as session:
        settings.put(session, "briefing.macro", {"KR": ["VIX", "NO_SUCH", "GOLD", "USD_KRW"]})
        gold = session.scalars(select(MacroSeries).where(MacroSeries.code == "GOLD")).one()
        gold.is_active = False
        session.commit()
    assert _macro_rows(client.get("/").text) == ["VIX - - -", "원/달러 - - -"]
    # 설정에 없는 시장은 구역만 남는다
    assert "이 시장에 싣는 거시지표가 없습니다" in _section(client.get("/?market=US").text, "macro")


def test_dashboard_macro_yoy_uses_same_calculation(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    with app.state.session_factory() as session:
        settings.put(session, "briefing.macro", {"KR": ["US_CPI"]})
        session.commit()
    _add_values(app, "US_CPI", CPI_VALUES)
    # 최근 값만 읽어도 12개월 전의 지수는 함께 읽는다
    assert _macro_rows(client.get("/").text) == ["미국 소비자물가 3.73% +0.73%p 26/11"]


def test_macro_stats_read_only_recent_values(app: FastAPI, client: TestClient) -> None:
    _fix_time(app)
    with app.state.session_factory() as session:
        settings.put(session, "briefing.macro", {"KR": ["WTI", "GOLD"]})
        session.commit()
    recent = TODAY - dt.timedelta(days=queries.MACRO_STAT_DAYS)
    # 최신 두 값만 쓰므로 약 14개월보다 오래된 값은 읽지 않는다
    _add_values(app, "WTI", {recent - dt.timedelta(days=1): 60.0, recent: 66.0})
    _add_values(app, "GOLD", {recent - dt.timedelta(days=1): 2000.0})
    assert _macro_rows(client.get("/").text) == [
        f"WTI 유가 66.00 - {recent:%y/%m/%d}",
        "금 현물 - - -",
    ]
    # 거시지표 화면은 지난 이벤트의 기간(30일)만큼 더 읽는다
    page = client.get("/macro").text
    assert "2,000.00" in _card(page, "GOLD") and "+10.00%" in _card(page, "WTI")
    with app.state.session_factory() as session:
        settings.put(session, "event.past_days", 0)
        session.commit()
    assert "자료 없음" in _card(client.get("/macro").text, "GOLD")


def test_dashboard_macro_sits_beside_disclosures_and_stacks_on_phone(client: TestClient) -> None:
    page = client.get("/").text
    assert '<section class="card col-5" id="macro">' in page
    assert '<section class="card col-7" id="disclosures">' in page
    assert page.index('id="macro"') < page.index('id="disclosures"')
    # 휴대폰 폭에서는 구역을 한 열로 쌓는다
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    narrow = css.split("@media (max-width: 860px)")[1]
    assert ".grid > * { grid-column: span 12; }" in narrow


def test_briefing_macro_default(app: FastAPI) -> None:
    with app.state.session_factory() as session:
        assert settings.get(session, "briefing.macro") == {
            "KR": ["USD_KRW", "KR_BOND_3Y", "GOLD", "WTI"],
            "US": ["US_BOND_10Y", "DXY", "VIX", "WTI", "GOLD"],
        }
        # 초기값의 코드는 모두 초기 지표에 있다
        codes = {series.code for series in queries.macro_series(session)}
    assert {code for market in settings.DEFAULTS["briefing.macro"].values() for code in market} <= (
        codes
    )


def test_days_left_and_month_filters() -> None:
    assert web.format_days_left(0) == "오늘" and web.format_days_left(3) == "D-3"
    assert web.format_month(dt.date(2026, 11, 1)) == "26/11" and web.format_month(None) == "-"
