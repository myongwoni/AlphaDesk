"""섹터 화면과 지난 브리핑 화면이 쓰는 조회 함수 테스트."""

import datetime as dt

from sqlalchemy.orm import Session

from alpha_desk import queries
from alpha_desk.domain import LeadingStatus, Market, SectorGroupKind, SymbolKind
from alpha_desk.models import (
    LeadingSectorDaily,
    LeadingStockDaily,
    MarketBriefing,
    PriceDaily,
    SectorGroup,
    SectorMember,
    SectorReturn,
    Symbol,
)

DAYS = [dt.date(2026, 12, 21) + dt.timedelta(days=offset) for offset in range(6)]
DAY = DAYS[-1]
NEW, KEEP, EXIT = LeadingStatus.NEW, LeadingStatus.KEEP, LeadingStatus.EXIT
THEME, ETF, CUSTOM = SectorGroupKind.THEME, SectorGroupKind.ETF, SectorGroupKind.CUSTOM


def _symbol(
    session: Session,
    code: str,
    market: Market = Market.KR,
    kind: SymbolKind = SymbolKind.STOCK,
    name: str | None = None,
) -> Symbol:
    symbol = Symbol(
        market=market,
        code=code,
        name=name or f"{code} 이름",
        kind=kind,
        currency="KRW" if market == Market.KR else "USD",
    )
    session.add(symbol)
    session.flush()
    return symbol


def _bar(session: Session, symbol: Symbol, date: dt.date) -> None:
    session.add(
        PriceDaily(symbol_id=symbol.id, date=date, open=1, high=1, low=1, close=1, volume=1)
    )
    session.flush()


def _group(
    session: Session, name: str, kind: str = THEME, market: Market = Market.KR, **values: object
) -> SectorGroup:
    group = SectorGroup(market=market, kind=kind, name=name, **values)
    session.add(group)
    session.flush()
    return group


def _leader(
    session: Session,
    group: SectorGroup,
    date: dt.date,
    status: LeadingStatus,
    streak: int,
    rank: int | None = 1,
) -> None:
    session.add(
        LeadingSectorDaily(
            market=group.market,
            date=date,
            group_id=group.id,
            rank=None if status == EXIT else rank,
            score=None if status == EXIT else 90.0,
            status=status,
            streak_days=streak,
        )
    )
    session.flush()


def _member(session: Session, group: SectorGroup, symbol: Symbol, **values: object) -> None:
    session.add(SectorMember(group_id=group.id, symbol_id=symbol.id, **values))
    session.flush()


def _stock(
    session: Session,
    group: SectorGroup,
    symbol: Symbol,
    rank: int,
    return_pct: float,
    trade_value: int,
    date: dt.date = DAY,
) -> None:
    session.add(
        LeadingStockDaily(
            market=group.market,
            date=date,
            group_id=group.id,
            symbol_id=symbol.id,
            rank=rank,
            return_pct=return_pct,
            trade_value=trade_value,
        )
    )
    session.flush()


# --- benchmark_day, briefing_days ---


def test_benchmark_day_is_last_bar_of_benchmark_index(session: Session) -> None:
    kospi = _symbol(session, "KOSPI", kind=SymbolKind.INDEX)
    kosdaq = _symbol(session, "KOSDAQ", kind=SymbolKind.INDEX)
    _bar(session, kospi, DAYS[0])
    _bar(session, kospi, DAYS[1])
    _bar(session, kosdaq, DAYS[3])  # 기준 지수가 아닌 지수는 보지 않는다
    _bar(session, _symbol(session, "SPX", Market.US, SymbolKind.INDEX), DAYS[4])

    assert queries.benchmark_day(session, Market.KR) == DAYS[1]
    assert queries.benchmark_day(session, Market.US) == DAYS[4]


def test_benchmark_day_without_bars_is_none(session: Session) -> None:
    _symbol(session, "KOSPI", kind=SymbolKind.INDEX)

    assert queries.benchmark_day(session, Market.KR) is None
    assert queries.benchmark_day(session, Market.US) is None


def test_briefing_days_in_ascending_order(session: Session) -> None:
    created = dt.datetime(2026, 12, 26, 9, 0, tzinfo=dt.UTC)
    for market, date in ((Market.US, DAYS[3]), (Market.US, DAYS[1]), (Market.KR, DAYS[2])):
        session.add(MarketBriefing(market=market, date=date, body="본문", created_at=created))
    session.flush()

    assert queries.briefing_days(session, Market.US) == [DAYS[1], DAYS[3]]
    assert queries.briefing_days(session, Market.KR) == [DAYS[2]]


def test_briefing_days_without_briefing_is_empty(session: Session) -> None:
    assert queries.briefing_days(session, Market.KR) == []


# --- leading_history ---


def test_leading_history_ongoing_exited_and_started_before_window(session: Session) -> None:
    ship, arms, chips, old, us = (
        _group(session, "조선"),
        _group(session, "방산"),
        _group(session, "반도체"),
        _group(session, "게임"),
        _group(session, "Energy", ETF, Market.US),
    )
    # 조선: 창보다 앞(DAYS[0])에 진입해 유지 중이다
    _leader(session, ship, DAYS[0], NEW, 1)
    for offset in range(1, 6):
        _leader(session, ship, DAYS[offset], KEEP, offset + 1)
    # 방산: 창 안에서 진입해 이틀 뒤 이탈했다가 다시 진입했다
    _leader(session, arms, DAYS[2], NEW, 1, rank=2)
    _leader(session, arms, DAYS[3], KEEP, 2, rank=2)
    _leader(session, arms, DAYS[4], EXIT, 2)
    _leader(session, arms, DAYS[5], NEW, 1, rank=2)
    # 반도체: 창보다 앞에서 진입해 창 안에서 이탈했다
    _leader(session, chips, DAYS[0], NEW, 1, rank=3)
    _leader(session, chips, DAYS[1], KEEP, 2, rank=3)
    _leader(session, chips, DAYS[2], KEEP, 3, rank=3)
    _leader(session, chips, DAYS[3], EXIT, 3)
    # 게임: 창의 첫날에 이탈만 했다(창 안에서 주도 섹터인 날이 없다)
    _leader(session, old, DAYS[1], NEW, 1, rank=4)
    _leader(session, old, DAYS[2], EXIT, 1)
    _leader(session, us, DAYS[5], NEW, 1)

    found = queries.leading_history(session, Market.KR, limit=4)  # DAYS[2]부터다

    assert found == [
        queries.LeadingSpan(arms.id, "방산", DAYS[5], None, 1),
        queries.LeadingSpan(arms.id, "방산", DAYS[2], DAYS[4], 2),
        queries.LeadingSpan(ship.id, "조선", DAYS[0], None, 6),
        queries.LeadingSpan(chips.id, "반도체", DAYS[0], DAYS[3], 3),
    ]
    # 창이 넓으면 게임의 구간도 든다
    game = queries.LeadingSpan(old.id, "게임", DAYS[1], DAYS[2], 1)
    assert queries.leading_history(session, Market.KR) == [*found[:2], game, *found[2:]]
    assert [span.name for span in queries.leading_history(session, Market.US)] == ["Energy"]


def test_leading_history_without_result_is_empty(session: Session) -> None:
    _group(session, "조선")

    assert queries.leading_history(session, Market.KR) == []


# --- sector_history, sector_returns ---


def test_sector_history_latest_first_up_to_limit(session: Session) -> None:
    ship, arms = _group(session, "조선"), _group(session, "방산")
    _leader(session, ship, DAYS[0], NEW, 1)
    _leader(session, ship, DAYS[1], KEEP, 2, rank=3)
    _leader(session, ship, DAYS[2], EXIT, 2)
    _leader(session, arms, DAYS[2], NEW, 1)

    rows = queries.sector_history(session, ship.id)

    assert [(row.date, row.rank, row.score, row.status, row.streak_days) for row in rows] == [
        (DAYS[2], None, None, EXIT, 2),
        (DAYS[1], 3, 90.0, KEEP, 2),
        (DAYS[0], 1, 90.0, NEW, 1),
    ]
    assert [row.date for row in queries.sector_history(session, ship.id, limit=2)] == DAYS[2:0:-1]
    assert queries.sector_history(session, arms.id + 1) == []


def test_sector_returns_by_date_with_stored_periods_only(session: Session) -> None:
    ship, arms = _group(session, "조선"), _group(session, "방산")
    for date, days, value in (
        (DAYS[1], 60, 3.4),
        (DAYS[1], 20, 1.2),
        (DAYS[0], 20, 0.5),  # 60일 값이 없는 날
    ):
        session.add(SectorReturn(group_id=ship.id, date=date, days=days, return_pct=value))
    session.flush()

    assert queries.sector_returns(session, ship.id) == [
        (DAYS[0], {20: 0.5}),
        (DAYS[1], {20: 1.2, 60: 3.4}),
    ]
    assert queries.sector_returns(session, arms.id) == []


# --- sector_members ---


def test_sector_members_theme_uses_last_collected_values(session: Session) -> None:
    ship = _group(session, "조선")
    a, b, c, d, e = (
        _symbol(session, code, name=name)
        for code, name in (("A", "가"), ("B", "나"), ("C", "다"), ("D", "라"), ("E", "마"))
    )
    _member(session, ship, a, return_pct=10.0, trade_value=100)
    _member(session, ship, b, return_pct=30.0, trade_value=300)
    _member(session, ship, c, return_pct=20.0, trade_value=200)
    _member(session, ship, e)  # 값이 없는 종목
    _member(session, ship, d)
    _stock(session, ship, c, 1, 20.0, 200)
    _stock(session, ship, a, 2, 10.0, 100)
    _stock(session, ship, b, 1, 30.0, 300, date=DAYS[0])  # 다른 날짜의 주도주

    rows = queries.sector_members(session, ship, DAY)

    # 주도주(순위순), 수익률이 높은 순, 값 없는 종목은 이름순이다
    assert rows == [
        queries.SectorMemberRow(c, 20.0, 200, 1),
        queries.SectorMemberRow(a, 10.0, 100, 2),
        queries.SectorMemberRow(b, 30.0, 300, None),
        queries.SectorMemberRow(d),
        queries.SectorMemberRow(e),
    ]
    # 날짜가 없으면 순위 없이 수익률순이다
    assert [(row.symbol, row.rank) for row in queries.sector_members(session, ship, None)] == [
        (b, None),
        (c, None),
        (a, None),
        (d, None),
        (e, None),
    ]


def test_sector_members_etf_and_custom_fill_leading_stocks_only(session: Session) -> None:
    tech = _group(session, "기술", ETF, Market.US)
    mine = _group(session, "내 그룹", CUSTOM, Market.US)
    aapl, msft, nvda = (_symbol(session, code, Market.US) for code in ("AAPL", "MSFT", "NVDA"))
    for symbol in (aapl, msft, nvda):
        # ETF 그룹에는 종목별 수집 값이 없다. 있어도 쓰지 않는다
        _member(session, tech, symbol, return_pct=99.0, trade_value=9)
    _member(session, mine, aapl)
    _stock(session, tech, nvda, 1, 12.5, 2_500_000_000)
    _stock(session, mine, aapl, 1, 3.0, 1_000)

    assert queries.sector_members(session, tech, DAY) == [
        queries.SectorMemberRow(nvda, 12.5, 2_500_000_000, 1),
        queries.SectorMemberRow(aapl),
        queries.SectorMemberRow(msft),
    ]
    assert queries.sector_members(session, mine, DAY) == [
        queries.SectorMemberRow(aapl, 3.0, 1_000, 1)
    ]
    assert queries.sector_members(session, tech, DAYS[0]) == [
        queries.SectorMemberRow(aapl),
        queries.SectorMemberRow(msft),
        queries.SectorMemberRow(nvda),
    ]


def test_sector_members_without_members_is_empty(session: Session) -> None:
    assert queries.sector_members(session, _group(session, "조선"), DAY) == []


# --- sector_groups, sector_group ---


def test_sector_groups_summary_in_name_order(session: Session) -> None:
    xlk = _symbol(session, "XLK", Market.US, SymbolKind.ETF)
    ship, arms = _group(session, "조선"), _group(session, "방산", is_active=False)
    tech = _group(session, "기술", ETF, Market.US, etf_symbol_id=xlk.id)
    for code in ("A", "B"):
        _member(session, ship, _symbol(session, code))
    _leader(session, arms, DAYS[0], NEW, 1)  # 마지막 판정일이 아니다
    _leader(session, ship, DAYS[1], NEW, 1)
    _leader(session, arms, DAYS[1], EXIT, 1)
    _leader(session, tech, DAYS[0], NEW, 1)

    assert queries.sector_groups(session, Market.KR) == [
        queries.SectorGroupRow(arms, 0, None, False),
        queries.SectorGroupRow(ship, 2, None, True),
    ]
    assert queries.sector_groups(session, Market.US) == [
        queries.SectorGroupRow(tech, 0, "XLK", True)
    ]


def test_sector_groups_filters(session: Session) -> None:
    _group(session, "조선")
    _group(session, "조선기자재", is_active=False)
    _group(session, "방산")
    _group(session, "조방원", CUSTOM)
    _group(session, "50%_할인")

    def names(**filters: object) -> list[str]:
        return [row.group.name for row in queries.sector_groups(session, Market.KR, **filters)]

    assert names(name="조선") == ["조선", "조선기자재"]
    assert names(name="조선", active=True) == ["조선"]
    assert names(active=False) == ["조선기자재"]
    assert names(kind=CUSTOM) == ["조방원"]
    assert names(name="%_") == ["50%_할인"]  # 찾는 글자의 `%`·`_`는 글자 그대로다
    assert names(name="없는 이름") == []
    assert queries.sector_groups(session, Market.US) == []


def test_sector_group_returns_one_even_when_off(session: Session) -> None:
    arms = _group(session, "방산", is_active=False)
    _member(session, arms, _symbol(session, "A"))
    _leader(session, arms, DAYS[0], KEEP, 3)

    assert queries.sector_group(session, arms.id) == queries.SectorGroupRow(arms, 1, None, True)
    assert queries.sector_group(session, arms.id + 1) is None
