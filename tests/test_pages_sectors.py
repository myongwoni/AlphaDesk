"""섹터 화면과 섹터 그룹 상세, 대시보드의 주도 섹터, 종목 상세의 수급 구역 숨김."""

import datetime as dt
import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from alpha_desk import queries
from alpha_desk.domain import LeadingStatus, Market, SectorGroupKind
from alpha_desk.models import (
    LeadingSectorDaily,
    LeadingStockDaily,
    SectorDaily,
    SectorGroup,
    SectorMember,
    SectorReturn,
    Symbol,
)
from tests.test_pages import DAY, EOK, _add_bars, _add_flow, _add_symbol, _section, _symbol_id

NEW, KEEP, EXIT = LeadingStatus.NEW, LeadingStatus.KEEP, LeadingStatus.EXIT
THEME, CUSTOM = SectorGroupKind.THEME, SectorGroupKind.CUSTOM
# 지수의 20일 수익률이 +3%, 60일 수익률이 +8%가 되는 일봉 61개(DG04 2절의 예시)
INDEX_BARS = [(100.0, 0)] * 40 + [(108 / 1.03, 0)] * 20 + [(108.0, 0)]
EMOJI = re.compile("[\U0001f000-\U0001faff\u2600-\u27bf]")


def _add_group(
    app: FastAPI,
    name: str,
    returns: tuple[float, float] | None = None,
    kind: str = THEME,
    change: float = 0.0,
    is_active: bool = True,
    date: dt.date = DAY,
) -> int:
    """국장 그룹을 만들고, 수익률을 주면 그 날짜의 20일·60일 수익률과 일간 값을 넣는다."""
    with app.state.session_factory() as session:
        group = SectorGroup(market=Market.KR, kind=kind, name=name, is_active=is_active)
        session.add(group)
        session.flush()
        group_id = group.id
        session.commit()
    if returns is not None:
        _add_values(app, group_id, returns, change, date)
    return group_id


def _add_values(
    app: FastAPI,
    group_id: int,
    returns: tuple[float, ...],
    change: float = 0.0,
    date: dt.date = DAY,
) -> None:
    """그 날짜의 기간 수익률(20일, 60일 순서로 준 만큼)과 일간 값."""
    with app.state.session_factory() as session:
        for days, value in zip((20, 60), returns, strict=False):
            session.add(SectorReturn(group_id=group_id, date=date, days=days, return_pct=value))
        session.add(SectorDaily(group_id=group_id, date=date, change_pct=change, member_count=5))
        session.commit()


def _add_leader(
    app: FastAPI,
    group_id: int,
    status: str,
    streak: int,
    rank: int = 1,
    date: dt.date = DAY,
    market: Market = Market.KR,
) -> None:
    exited = status == EXIT
    with app.state.session_factory() as session:
        session.add(
            LeadingSectorDaily(
                market=market,
                date=date,
                group_id=group_id,
                rank=None if exited else rank,
                score=None if exited else 96.4,
                status=status,
                streak_days=streak,
            )
        )
        session.commit()


def _add_member(app: FastAPI, group_id: int, code: str, **values: object) -> None:
    with app.state.session_factory() as session:
        session.add(SectorMember(group_id=group_id, symbol_id=_symbol_id(app, code), **values))
        session.commit()


def _add_stock(
    app: FastAPI,
    group_id: int,
    code: str,
    rank: int,
    return_pct: float,
    trade_value: int,
    market: Market = Market.KR,
) -> None:
    with app.state.session_factory() as session:
        session.add(
            LeadingStockDaily(
                market=market,
                date=DAY,
                group_id=group_id,
                symbol_id=_symbol_id(app, code),
                rank=rank,
                return_pct=return_pct,
                trade_value=trade_value,
            )
        )
        session.commit()


def _example(app: FastAPI) -> dict[str, int]:
    """DG04 2절 예시의 그룹 다섯 개. 조선·방산·원자력이 주도 섹터로 뽑힌다."""
    _add_bars(app, "KOSPI", INDEX_BARS)
    values = {
        "조선": (18.0, 45.0),
        "방산": (12.0, 30.0),
        "원자력": (9.0, 10.0),
        "은행": (1.0, 12.0),
        "2차전지": (6.0, -4.0),
    }
    return {name: _add_group(app, name, returns) for name, returns in values.items()}


def _row(html: str, name: str) -> str:
    """표에서 그 이름의 링크가 든 줄."""
    row = re.search(rf"<tr>(?:(?!</tr>).)*>{name}</a>.*?</tr>", html, re.DOTALL)
    assert row is not None, f"{name} 줄이 없습니다"
    return row.group(0)


def _cells(row: str) -> list[str]:
    return re.findall(r'<td class="num[^>]*>([^<]*)</td>', row)


# --- 섹터 목록 ---


def test_sectors_shows_leaders_ranking_and_history(app: FastAPI, client: TestClient) -> None:
    ids = _example(app)
    _add_leader(app, ids["조선"], KEEP, 12, rank=1)
    _add_leader(app, ids["방산"], NEW, 1, rank=2)
    _add_leader(app, ids["2차전지"], EXIT, 26)
    _add_symbol(app, Market.KR, "000010", "예시조선", is_watch=False)
    _add_stock(app, ids["조선"], "000010", 1, 32.0, 5210 * EOK)

    response = client.get("/sectors")

    assert response.status_code == 200
    page = response.text
    assert "기준일 26/12/24 (목) · 비교 지수 KOSPI 20일 +3.00% · 60일 +8.00%" in page
    assert '<a href="/sectors" class="active">섹터</a>' in page
    leaders = _section(page, "leaders")
    ship = _row(leaders, "조선")
    # 순위, 점수(지금 계산한 값), 20일, 60일
    assert _cells(ship) == ["1", "100.00", "+18.00%", "+45.00%"]
    assert f'href="/sectors/{ids["조선"]}"' in ship and "테마" in ship
    assert '<span class="badge">유지 12일</span>' in ship
    assert '<a href="/symbols/KR/000010">예시조선</a> <span class="up">+32.00%</span>' in ship
    assert '<span class="badge new">신규</span>' in _row(leaders, "방산")
    assert "이탈: 2차전지" in leaders
    assert "주도 섹터 없음" not in page and "판정하지 못했습니다" not in page

    ranking = _section(page, "ranking")
    assert "5개 중 5개 표시" in ranking
    assert '<span class="badge new">주도 1위</span>' in _row(ranking, "조선")
    assert '<span class="badge new">주도 3위</span>' in _row(ranking, "원자력")
    assert '<span class="badge">20일이 지수보다 낮음</span>' in _row(ranking, "은행")
    assert '<span class="badge">60일이 0 이하</span>' in _row(ranking, "2차전지")
    assert _cells(_row(ranking, "은행")) == ["25.00", "+1.00%", "+12.00%", "0.00%"]
    # 기본은 점수 내림차순이다
    order = re.findall(r'<td class="name" data-sort="([^"]*)"', ranking)
    assert order == ["조선", "방산", "원자력", "은행", "2차전지"]
    assert "지금의 기준과 그룹 구성으로 계산한 값이다" in ranking
    # 주도 섹터 표의 점수도 지금 계산한 값임을 그 표 아래에서 알린다
    assert "점수는 지금의 기준과 그룹 구성으로 계산한 값이다." in leaders

    history = _section(page, "history")
    assert "26/12/24" in _row(history, "방산") and "유지 중" in _row(history, "방산")
    assert _cells(_row(history, "조선")) == ["12일"]
    assert "2차전지" not in history  # 창의 첫날에 이탈만 한 구간은 없다
    assert "2026-" not in page and not EMOJI.search(page)


def test_sectors_filters_by_name_and_kind(app: FastAPI, client: TestClient) -> None:
    _example(app)
    _add_group(app, "조방원", (13.0, 28.0), kind=CUSTOM)

    by_name = _section(client.get("/sectors?q=조").text, "ranking")
    assert "6개 중 2개 표시" in by_name
    assert ">조선</a>" in by_name and ">조방원</a>" in by_name and ">방산</a>" not in by_name
    assert 'value="조"' in by_name  # 넣은 검색어가 남는다

    by_kind = _section(client.get("/sectors?kind=custom").text, "ranking")
    assert "6개 중 1개 표시" in by_kind and ">조방원</a>" in by_kind
    assert '<option value="custom" selected>사용자 정의</option>' in by_kind

    nothing = _section(client.get("/sectors?q=없는이름").text, "ranking")
    assert "조건에 맞는 그룹이 없습니다" in nothing and "6개 중 0개 표시" in nothing

    # 검색어는 관리의 섹터 그룹 화면과 같이 50자까지만 쓴다
    _add_group(app, "가" * 50, (1.0, 1.0))
    long = _section(client.get(f"/sectors?q={'가' * 60}").text, "ranking")
    assert "7개 중 1개 표시" in long and f'value="{"가" * 50}"' in long


def test_sectors_escapes_group_name_and_query(app: FastAPI, client: TestClient) -> None:
    script = "<script>alert(1)</script>"
    escaped = "&lt;script&gt;alert(1)&lt;/script&gt;"
    ids = _example(app)
    group_id = _add_group(app, script, (30.0, 60.0))
    _add_leader(app, group_id, NEW, 1)
    _add_leader(app, ids["조선"], EXIT, 3)
    with app.state.session_factory() as session:
        session.get_one(SectorGroup, ids["조선"]).name = f"{script}2"
        session.commit()

    page = client.get("/sectors", params={"q": "<script>"}).text

    # `<script>`는 공통 틀의 것 하나뿐이다. 주도 섹터, 이탈, 전체 순위, 이력에 이름이 나온다
    assert script not in page and page.count("<script>") == 1
    for section in ("leaders", "ranking", "history"):
        assert escaped in _section(page, section), section
    assert f"이탈: {escaped}2" in _section(page, "leaders")
    assert 'name="q" value="&lt;script&gt;"' in page
    detail = client.get(f"/sectors/{group_id}").text
    assert script not in detail and f"<h1>{escaped} <small>" in detail


def test_sectors_unknown_market_or_kind_is_400(client: TestClient) -> None:
    assert client.get("/sectors?market=JP").status_code == 400
    response = client.get("/sectors?kind=industry")
    assert response.status_code == 400
    assert "알 수 없는 종류입니다: industry" in response.text


def test_sectors_unjudgeable_day_shows_reason(app: FastAPI, client: TestClient) -> None:
    _add_bars(app, "KOSPI", [(100.0, 0)] * 10)  # 60일 수익률을 낼 수 없다
    _add_group(app, "조선", (18.0, 45.0), change=4.1)

    page = client.get("/sectors").text

    leaders = _section(page, "leaders")
    assert "판정하지 못했습니다: KR 26/12/24 (지수 일봉 부족)" in leaders
    assert "주도 섹터 없음" not in leaders
    assert "기준일 26/12/24 (목) · 비교 지수 KOSPI</span>" in page  # 지수 수익률이 없다
    # 수익률과 일간 값만 있고 점수와 자격은 비어 있다
    row = _row(_section(page, "ranking"), "조선")
    assert _cells(row) == ["-", "+18.00%", "+45.00%", "+4.10%"]
    assert '<span class="flat">-</span>' in row


def test_sectors_judgeable_day_without_leaders_says_none(app: FastAPI, client: TestClient) -> None:
    _example(app)  # 저장된 판정이 없다

    leaders = _section(client.get("/sectors").text, "leaders")

    assert "주도 섹터 없음" in leaders and "판정하지 못했습니다" not in leaders


def test_sectors_without_values_shows_guide(app: FastAPI, client: TestClient) -> None:
    empty = client.get("/sectors")
    assert empty.status_code == 200
    assert "켜진 섹터 그룹이 없습니다. 수집이 한 번 끝나면 보입니다" in empty.text
    assert "주도 섹터였던 그룹이 없습니다" in empty.text
    assert "기준일" not in empty.text  # 지수 일봉이 없다

    _add_bars(app, "KOSPI", INDEX_BARS)
    _add_group(app, "값 없는 테마")
    leaders = _section(client.get("/sectors").text, "leaders")
    assert "섹터 값이 없습니다. 수집이 한 번 끝나면 보입니다" in leaders
    assert "판정하지 못했습니다" not in leaders


def test_sectors_us_shows_etf_groups(app: FastAPI, client: TestClient) -> None:
    _add_bars(app, "SPX", INDEX_BARS)
    with app.state.session_factory() as session:
        groups = list(
            session.scalars(
                select(SectorGroup).where(SectorGroup.market == Market.US).order_by(SectorGroup.id)
            )
        )
        group_id, name = groups[0].id, groups[0].name
    _add_values(app, group_id, (10.0, 20.0))
    _add_leader(app, group_id, NEW, 1, market=Market.US)

    page = client.get("/sectors?market=US").text

    assert "비교 지수 S&amp;P 500 20일 +3.00% · 60일 +8.00%" in page
    assert f"{len(groups)}개 중 {len(groups)}개 표시" in page
    row = _row(_section(page, "leaders"), re.escape(name))
    assert "대표 ETF" in row and '<span class="badge new">신규</span>' in row
    assert '<a href="/sectors?market=US" class="active">미장</a>' in page


# --- 섹터 그룹 상세 ---


def test_sector_detail_theme_shows_all_member_values(app: FastAPI, client: TestClient) -> None:
    ids = _example(app)
    group_id = ids["조선"]
    _add_leader(app, group_id, NEW, 1, date=DAY - dt.timedelta(days=1), rank=4)
    _add_leader(app, group_id, KEEP, 12)
    for code, name in (("000010", "예시조선"), ("000020", "조선B"), ("000030", "값없음")):
        _add_symbol(app, Market.KR, code, name, is_watch=False)
    _add_member(app, group_id, "000010", return_pct=32.0, trade_value=5210 * EOK)
    _add_member(app, group_id, "000020", return_pct=-2.5, trade_value=1200 * EOK)
    _add_member(app, group_id, "000030")
    _add_stock(app, group_id, "000010", 1, 32.0, 5210 * EOK)

    response = client.get(f"/sectors/{group_id}")

    assert response.status_code == 200
    page = response.text
    assert "<h1>조선 <small>테마 · 국장</small></h1>" in page
    assert '<span class="badge new">주도 섹터 1위</span>' in page
    assert '<span class="badge">유지 12일</span>' in page
    assert 'href="/sectors?market=KR"' in page and "기준일 26/12/24 (목)" in page
    assert "꺼짐" not in page
    summary = _section(page, "summary")
    for text in ("<b>100.00</b>", ">+18.00%</b>", ">+45.00%</b>", "<b>3개</b>", "<b>주도 1위</b>"):
        assert text in summary
    assert "대표 ETF" not in summary

    members = _section(page, "members")
    assert "거래대금 (억 원)" in members and "20일 수익률" in members
    first = _row(members, "예시조선")
    assert 'href="/symbols/KR/000010"' in first and '<span class="badge new">1위</span>' in first
    assert _cells(first) == ["+32.00%", "5,210"]
    # 테마는 주도주가 아닌 종목도 마지막 수집 값을 적는다
    assert _cells(_row(members, "조선B")) == ["-2.50%", "1,200"]
    assert _cells(_row(members, "값없음")) == ["-", "-"]
    assert "마지막으로 수집한 값이다" in members and "주도주만 적는다" not in members

    history = _section(page, "history")
    rows = re.findall(r"<tr>\s*<td>([^<]*)</td>", history)
    assert rows == ["26/12/24", "26/12/23"]
    assert ">96.40</td>" in history and '<span class="badge new">신규</span>' in history

    # 수익률 이력이 하루뿐이면 차트 대신 안내를 적는다
    assert "수익률 이력이 이틀 치 이상 쌓이면 그립니다" in page
    assert "return-chart" not in page and "lightweight-charts" not in page
    assert "2026-" not in page and not EMOJI.search(page)


def test_sector_detail_draws_chart_with_two_days(app: FastAPI, client: TestClient) -> None:
    group_id = _add_group(app, "조선", (18.0, 45.0))
    _add_values(app, group_id, (17.0, 44.0), date=DAY - dt.timedelta(days=1))

    page = client.get(f"/sectors/{group_id}").text

    assert f'id="return-chart" data-src="/api/sectors/{group_id}/returns"' in page
    assert 'id="return-legend"' in page and "/static/chart.js" in page
    assert "TradingView Lightweight Charts" in page
    assert "이틀 치 이상" not in page
    assert "주도 섹터로 판정된 적이 없습니다" in page and "구성 종목이 없습니다" in page


def test_sector_detail_etf_group_shows_leading_stock_values_only(
    app: FastAPI, client: TestClient
) -> None:
    _add_bars(app, "SPX", INDEX_BARS)
    with app.state.session_factory() as session:
        group = session.scalars(
            select(SectorGroup).where(SectorGroup.market == Market.US).order_by(SectorGroup.id)
        ).first()
        assert group is not None and group.etf_symbol_id is not None
        group_id = group.id
        codes = [member.symbol.code for member in queries.sector_members(session, group, None)]
        found = queries.sector_group(session, group_id)
        assert found is not None
        etf_code = found.etf_code
    assert len(codes) >= 2
    _add_stock(app, group_id, codes[0], 1, 12.5, 1_234_400_000, market=Market.US)

    page = client.get(f"/sectors/{group_id}").text

    assert "<small>대표 ETF · 미장</small>" in page
    assert f'<a href="/symbols/US/{etf_code}">{etf_code}</a>' in _section(page, "summary")
    members = _section(page, "members")
    assert "거래대금 (백만 달러)" in members
    rows = re.findall(r"<tr>\s*<td class=\"name\">.*?</tr>", members, re.DOTALL)
    assert len(rows) == len(codes)
    # 주도주가 맨 위이고 값은 주도주만 있다
    assert f"/symbols/US/{codes[0]}" in rows[0] and '<span class="badge new">1위</span>' in rows[0]
    assert _cells(rows[0]) == ["+12.50%", "1,234"]
    assert all(_cells(row) == ["-", "-"] for row in rows[1:])
    assert "주도주만 적는다" in members


def test_sector_detail_inactive_group_shows_off_badge(app: FastAPI, client: TestClient) -> None:
    _add_bars(app, "KOSPI", INDEX_BARS)
    group_id = _add_group(app, "꺼진 테마", (18.0, 45.0), is_active=False)

    page = client.get(f"/sectors/{group_id}").text

    assert '<span class="badge warn">꺼짐</span>' in page
    summary = _section(page, "summary")
    # 전체 순위에 없어 점수와 자격이 없다. 저장된 수익률은 보여 준다
    assert "<b>-</b>" in summary and "<b>꺼짐</b>" in summary and ">+18.00%</b>" in summary


def test_sector_detail_hides_leader_badge_when_last_day_is_not_judged(
    app: FastAPI, client: TestClient
) -> None:
    """기준일을 판정하지 못했으면 앞선 판정일의 배지를 기준일 옆에 적지 않는다."""
    _add_bars(app, "KOSPI", INDEX_BARS)
    yesterday = DAY - dt.timedelta(days=1)
    group_id = _add_group(app, "조선", (18.0, 45.0), date=yesterday)
    _add_leader(app, group_id, KEEP, 12, date=yesterday)  # 마지막 판정일은 어제다

    page = client.get(f"/sectors/{group_id}").text

    head = page.split('<div class="page-head">')[1].split("</div>")[0]
    assert "기준일 26/12/24 (목)" in head
    assert "주도 섹터 1위" not in head and "유지 12일" not in head
    # 판정 이력에는 그대로 남는다
    assert '<span class="badge">유지 12일</span>' in _section(page, "history")


def test_sector_detail_small_trade_value_is_not_zero(app: FastAPI, client: TestClient) -> None:
    group_id = _add_group(app, "조선", (18.0, 45.0))
    values = {"000010": 4_000_000, "000020": 0, "000030": 60_000_000}
    for code, trade_value in values.items():
        _add_symbol(app, Market.KR, code, f"종목{code}", is_watch=False)
        _add_member(app, group_id, code, return_pct=1.0, trade_value=trade_value)

    members = _section(client.get(f"/sectors/{group_id}").text, "members")

    # 0보다 크지만 억으로 반올림하면 0인 값은 0과 구분한다. 진짜 0과 반올림해 1인 값은 그대로다
    assert _cells(_row(members, "종목000010")) == ["+1.00%", "1 미만"]
    assert _cells(_row(members, "종목000020")) == ["+1.00%", "0"]
    assert _cells(_row(members, "종목000030")) == ["+1.00%", "1"]


def test_sector_detail_unknown_id_is_404_and_bad_id_is_400(client: TestClient) -> None:
    missing = client.get("/sectors/99999")
    assert missing.status_code == 404
    assert "섹터 그룹을 찾지 못했습니다: 99999" in missing.text
    assert client.get("/sectors/abc").status_code == 400
    # SQLite 정수 범위를 넘는 번호는 조회하기 전에 막는다
    for group_id in ("9" * 20, "-" + "9" * 20):
        assert client.get(f"/sectors/{group_id}").status_code == 400
        assert client.get(f"/api/sectors/{group_id}/returns").status_code == 400
    assert client.get(f"/sectors/{2**63 - 1}").status_code == 404


# --- 대시보드의 주도 섹터 ---


def test_dashboard_shows_leading_sector_chips(app: FastAPI, client: TestClient) -> None:
    ids = _example(app)
    _add_leader(app, ids["조선"], KEEP, 12, rank=1)
    _add_leader(app, ids["방산"], NEW, 1, rank=2)
    _add_leader(app, ids["2차전지"], EXIT, 26)

    leading = _section(client.get("/").text, "leading")

    assert 'href="/sectors?market=KR"' in leading
    chips = re.findall(r'<a class="chip" href="([^"]*)">(.*?)</a>', leading)
    assert [href for href, _ in chips] == [f"/sectors/{ids['조선']}", f"/sectors/{ids['방산']}"]
    assert chips[0][1] == (
        '<b>조선</b><small>유지 12일 · 20일 <span class="up">+18.00%</span></small>'
    )
    assert chips[1][1] == (
        '<b>방산 <span class="badge new">신규</span></b>'
        '<small>20일 <span class="up">+12.00%</span></small>'
    )
    assert "주도 섹터 없음" not in leading and "2차전지" not in leading


def test_dashboard_without_leading_sectors_says_none(app: FastAPI, client: TestClient) -> None:
    assert "주도 섹터 없음" in _section(client.get("/").text, "leading")
    ids = _example(app)
    # 기준 지수의 마지막 일봉 날짜가 아닌 날의 판정은 싣지 않는다
    _add_leader(app, ids["조선"], NEW, 1, date=DAY - dt.timedelta(days=1))
    kr = _section(client.get("/").text, "leading")
    assert "주도 섹터 없음" in kr and "chip" not in kr
    us = _section(client.get("/?market=US").text, "leading")
    assert "주도 섹터 없음" in us and 'href="/sectors?market=US"' in us


def test_dashboard_reads_benchmark_day_from_index_quotes(
    app: FastAPI, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """기준 지수의 마지막 일봉 날짜는 이미 읽은 지수 시세에서 얻는다. 꺼져 있으면 따로 조회한다."""
    ids = _example(app)
    _add_leader(app, ids["조선"], NEW, 1)
    asked: list[Market] = []
    find = queries.benchmark_day

    def benchmark_day(session: Session, market: Market) -> dt.date | None:
        asked.append(market)
        return find(session, market)

    monkeypatch.setattr(queries, "benchmark_day", benchmark_day)

    assert ">조선" in _section(client.get("/").text, "leading")
    assert asked == []

    # 기준 지수를 끄면 지수 카드에서 빠지지만 주도 섹터는 그대로 보인다
    with app.state.session_factory() as session:
        session.get_one(Symbol, _symbol_id(app, "KOSPI")).is_active = False
        session.commit()
    assert ">조선" in _section(client.get("/").text, "leading")
    assert asked == [Market.KR]


# --- 종목 상세의 수급 구역 ---


def test_symbol_page_hides_empty_flow_section_of_unwatched_stock(
    app: FastAPI, client: TestClient
) -> None:
    _add_symbol(app, Market.KR, "000010", "자동등록", is_watch=False)
    _add_symbol(app, Market.KR, "000020", "관심종목")
    _add_bars(app, "000010", [(100, 10), (101, 10)])

    hidden = client.get("/symbols/KR/000010").text
    assert "수급" not in hidden and "flow-chart" not in hidden
    # 관심종목은 수급이 없어도 구역과 안내를 그대로 둔다
    assert "수급 데이터가 없습니다" in client.get("/symbols/KR/000020").text

    # 관심종목이 아니어도 수급 행이 있으면 보여 준다
    _add_flow(app, "000010", DAY, 10 * EOK, -10 * EOK)
    assert 'id="flow-chart"' in client.get("/symbols/KR/000010").text
