"""증시 브리핑의 재료를 읽는 조회 함수 테스트. 모두 날짜를 받는다."""

import datetime as dt

from sqlalchemy.orm import Session

from alpha_desk import queries
from alpha_desk.domain import (
    EventCategory,
    Importance,
    LeadingStatus,
    Market,
    RunStatus,
    Sentiment,
    SymbolKind,
)
from alpha_desk.models import (
    CollectRun,
    Disclosure,
    Event,
    InvestorFlowDaily,
    LeadingSectorDaily,
    LeadingStockDaily,
    MacroSeries,
    MacroValue,
    MarketBriefing,
    NewsSummary,
    PriceDaily,
    SectorGroup,
    SectorReturn,
    Symbol,
)

DAY = dt.date(2026, 12, 30)  # 수요일
PREV = dt.date(2026, 12, 29)
NEXT = dt.date(2026, 12, 31)
EMPTY = dt.date(2026, 12, 24)  # 값이 없는 날
BASE = dt.datetime(2026, 12, 30, 7, 0, tzinfo=dt.UTC)  # 한국시간 16:00


def _symbol(
    session: Session,
    code: str,
    market: Market = Market.KR,
    kind: SymbolKind = SymbolKind.STOCK,
    **values: object,
) -> Symbol:
    fields: dict[str, object] = {
        "market": market,
        "code": code,
        "name": f"{code} 이름",
        "kind": kind,
        "currency": "KRW" if market == Market.KR else "USD",
        "is_watch": kind != SymbolKind.INDEX,
    }
    symbol = Symbol(**(fields | values))
    session.add(symbol)
    session.flush()
    return symbol


def _bar(session: Session, symbol: Symbol, date: dt.date, close: float, volume: int = 10) -> None:
    session.add(
        PriceDaily(
            symbol_id=symbol.id,
            date=date,
            open=close,
            high=close,
            low=close,
            close=close,
            volume=volume,
        )
    )
    session.flush()


def _flow(session: Session, symbol: Symbol, date: dt.date, foreign: int) -> None:
    session.add(
        InvestorFlowDaily(
            symbol_id=symbol.id,
            date=date,
            foreign_net=foreign,
            institution_net=-foreign // 2,
            individual_net=-foreign // 2,
        )
    )
    session.flush()


def _group(session: Session, name: str, market: Market = Market.KR) -> int:
    group = SectorGroup(market=market, kind="theme", name=name)
    session.add(group)
    session.flush()
    return group.id


def _leader(
    session: Session,
    group_id: int,
    date: dt.date,
    rank: int | None,
    status: LeadingStatus,
    streak: int,
    market: Market = Market.KR,
) -> None:
    session.add(
        LeadingSectorDaily(
            market=market,
            date=date,
            group_id=group_id,
            rank=rank,
            score=None if rank is None else 100.0 - rank,
            status=status,
            streak_days=streak,
        )
    )
    session.flush()


def _returns(session: Session, group_id: int, date: dt.date, r20: float, r60: float) -> None:
    session.add(SectorReturn(group_id=group_id, date=date, days=20, return_pct=r20))
    session.add(SectorReturn(group_id=group_id, date=date, days=60, return_pct=r60))
    session.flush()


def _event(session: Session, key: str, date: dt.date, **values: object) -> Event:
    fields: dict[str, object] = {
        "source": "manual",
        "source_id": key,
        "date": date,
        "region": "US",
        "category": EventCategory.DATA,
        "importance": Importance.HIGH,
        "title": key,
    }
    event = Event(**(fields | values))
    session.add(event)
    session.flush()
    return event


def _disclosure(
    session: Session, symbol: Symbol, source_id: str, filed_at: dt.datetime
) -> Disclosure:
    disclosure = Disclosure(
        symbol_id=symbol.id,
        source="dart",
        source_id=source_id,
        title=f"공시 {source_id}",
        form_type=None,
        filed_at=filed_at,
        url=f"https://example.com/{source_id}",
    )
    session.add(disclosure)
    session.flush()
    return disclosure


def _briefing(
    session: Session,
    date: dt.date,
    ai_text: str | None,
    created_at: dt.datetime,
    market: Market = Market.KR,
) -> MarketBriefing:
    briefing = MarketBriefing(
        market=market, date=date, body=f"{date} 본문", ai_text=ai_text, created_at=created_at
    )
    session.add(briefing)
    session.flush()
    return briefing


def _run(
    session: Session,
    started_at: dt.datetime,
    status: RunStatus,
    error_message: str | None = None,
    job: str = "collect_kr",
) -> CollectRun:
    finished = None if status == RunStatus.RUNNING else started_at + dt.timedelta(minutes=5)
    run = CollectRun(
        job=job,
        started_at=started_at,
        finished_at=finished,
        status=status,
        error_message=error_message,
    )
    session.add(run)
    session.flush()
    return run


# --- quotes ---


def test_quotes_with_day_uses_bars_up_to_that_day(session: Session) -> None:
    symbol = _symbol(session, "005930")
    for date, close in [(PREV, 100.0), (DAY, 110.0), (NEXT, 99.0)]:
        _bar(session, symbol, date, close)
    _flow(session, symbol, DAY, 500)
    _flow(session, symbol, NEXT, -700)

    (quote,) = queries.quotes(session, [symbol], DAY)
    (latest,) = queries.quotes(session, [symbol])

    assert (quote.date, quote.close, quote.change) == (DAY, 110.0, 10.0)
    assert quote.change_pct is not None and round(quote.change_pct, 2) == 10.0
    assert quote.foreign_net == 500
    # 날짜를 주지 않으면 기존대로 가장 최근 봉이다
    assert (latest.date, latest.close, latest.foreign_net) == (NEXT, 99.0, -700)


def test_quotes_with_day_before_first_bar_is_empty(session: Session) -> None:
    symbol, other = _symbol(session, "005930"), _symbol(session, "000660")
    _bar(session, symbol, DAY, 110.0)
    _bar(session, other, PREV, 50.0)

    quotes = queries.quotes(session, [symbol, other], PREV)

    # 그 날짜까지 일봉이 없는 종목은 값이 없고, 받은 순서는 지킨다
    assert quotes[0] == queries.Quote(symbol)
    assert (quotes[1].date, quotes[1].close, quotes[1].change) == (PREV, 50.0, None)


def test_quotes_with_day_keeps_earlier_bar_date(session: Session) -> None:
    """그 날짜의 일봉이 없으면 앞선 봉의 요약이다. 쓰는 쪽이 `date`로 가린다."""
    symbol = _symbol(session, "005930")
    _bar(session, symbol, PREV, 100.0)
    _flow(session, symbol, DAY, 500)

    (quote,) = queries.quotes(session, [symbol], DAY)

    assert (quote.date, quote.close, quote.foreign_net) == (PREV, 100.0, None)


# --- market_flows ---


def test_market_flows_returns_index_rows_of_that_day(session: Session) -> None:
    kospi = _symbol(session, "KOSPI", kind=SymbolKind.INDEX)
    kosdaq = _symbol(session, "KOSDAQ", kind=SymbolKind.INDEX)
    stock = _symbol(session, "005930")
    _flow(session, kospi, DAY, 321_000_000_000)
    _flow(session, kospi, PREV, 1)
    _flow(session, kosdaq, DAY, -42_000_000_000)
    _flow(session, stock, DAY, 7)  # 종목의 수급은 시장 수급이 아니다

    flows = queries.market_flows(session, Market.KR, DAY)

    assert list(flows) == ["KOSPI", "KOSDAQ"]
    assert flows["KOSPI"].foreign_net == 321_000_000_000
    assert flows["KOSDAQ"].foreign_net == -42_000_000_000
    assert queries.market_flows(session, Market.KR, PREV)["KOSPI"].foreign_net == 1
    assert list(queries.market_flows(session, Market.KR, PREV)) == ["KOSPI"]


def test_market_flows_without_values_is_empty(session: Session) -> None:
    kospi = _symbol(session, "KOSPI", kind=SymbolKind.INDEX)
    _symbol(session, "SPX", Market.US, SymbolKind.INDEX)
    _flow(session, kospi, DAY, 1)

    assert queries.market_flows(session, Market.KR, EMPTY) == {}
    assert queries.market_flows(session, Market.US, DAY) == {}


# --- leading_sectors, leading_stocks ---


def test_leading_sectors_in_rank_order_with_exited_names(session: Session) -> None:
    ship, arms, battery, old = (
        _group(session, name) for name in ("조선", "방산", "2차전지", "게임")
    )
    _leader(session, arms, DAY, 2, LeadingStatus.NEW, 1)
    _leader(session, ship, DAY, 1, LeadingStatus.KEEP, 12)
    _leader(session, old, DAY, None, LeadingStatus.EXIT, 3)
    _leader(session, battery, DAY, None, LeadingStatus.EXIT, 5)
    _returns(session, ship, DAY, 18.2, 45.0)
    _returns(session, arms, DAY, 12.4, 30.1)
    _returns(session, ship, PREV, 1.0, 2.0)  # 전날 값은 쓰지 않는다
    _leader(session, battery, PREV, 1, LeadingStatus.KEEP, 5)
    _returns(session, battery, PREV, 9.0, 10.0)

    sectors, exited = queries.leading_sectors(session, Market.KR, DAY)

    keep, new = LeadingStatus.KEEP, LeadingStatus.NEW
    assert sectors == [
        queries.LeadingSector(ship, "조선", 1, keep, 12, {20: 18.2, 60: 45.0}, "theme"),
        queries.LeadingSector(arms, "방산", 2, new, 1, {20: 12.4, 60: 30.1}, "theme"),
    ]
    assert exited == ["2차전지", "게임"]  # 그룹 id순
    assert queries.leading_sectors(session, Market.KR, PREV) == (
        [queries.LeadingSector(battery, "2차전지", 1, keep, 5, {20: 9.0, 60: 10.0}, "theme")],
        [],
    )


def test_leading_sectors_without_result_is_empty(session: Session) -> None:
    ship = _group(session, "조선")
    us = _group(session, "Energy", Market.US)
    _leader(session, ship, DAY, 1, LeadingStatus.NEW, 1)
    _leader(session, us, DAY, 1, LeadingStatus.NEW, 1, Market.US)

    assert queries.leading_sectors(session, Market.KR, EMPTY) == ([], [])
    # 시장이 다르면 섞이지 않는다
    assert [s.name for s in queries.leading_sectors(session, Market.US, DAY)[0]] == ["Energy"]
    assert [s.name for s in queries.leading_sectors(session, Market.KR, DAY)[0]] == ["조선"]


def test_leading_sectors_exit_only_day(session: Session) -> None:
    ship = _group(session, "조선")
    _leader(session, ship, DAY, None, LeadingStatus.EXIT, 4)

    assert queries.leading_sectors(session, Market.KR, DAY) == ([], ["조선"])


def test_leading_sectors_without_returns_has_empty_returns(session: Session) -> None:
    ship = _group(session, "조선")
    _leader(session, ship, DAY, 1, LeadingStatus.NEW, 1)

    sectors, _ = queries.leading_sectors(session, Market.KR, DAY)

    assert sectors[0].returns == {}


def test_leading_stocks_by_group_in_rank_order(session: Session) -> None:
    ship, arms = _group(session, "조선"), _group(session, "방산")
    a, b, c = (_symbol(session, code, is_watch=False) for code in ("A", "B", "C"))
    for group_id, symbol, rank, date in [
        (ship, b, 2, DAY),
        (ship, a, 1, DAY),
        (arms, a, 1, DAY),  # 여러 섹터에 속한 종목은 섹터마다 싣는다
        (ship, c, 1, PREV),
    ]:
        session.add(
            LeadingStockDaily(
                market=Market.KR,
                date=date,
                group_id=group_id,
                symbol_id=symbol.id,
                rank=rank,
                return_pct=10.0 * rank,
                trade_value=1_000 * rank,
            )
        )
    session.flush()

    stocks = queries.leading_stocks(session, Market.KR, DAY)

    assert stocks == {
        ship: [
            queries.LeadingStock(a.id, "A 이름", 10.0, 1_000, "KRW", "A"),
            queries.LeadingStock(b.id, "B 이름", 20.0, 2_000, "KRW", "B"),
        ],
        arms: [queries.LeadingStock(a.id, "A 이름", 10.0, 1_000, "KRW", "A")],
    }
    assert [stock.name for stock in queries.leading_stocks(session, Market.KR, PREV)[ship]] == [
        "C 이름"
    ]
    assert queries.leading_stocks(session, Market.KR, EMPTY) == {}
    assert queries.leading_stocks(session, Market.US, DAY) == {}


def test_leading_stocks_us_trade_value_is_in_dollars(session: Session) -> None:
    energy = _group(session, "Energy", Market.US)
    xom = _symbol(session, "XOM", Market.US, is_watch=False)
    session.add(
        LeadingStockDaily(
            market=Market.US,
            date=DAY,
            group_id=energy,
            symbol_id=xom.id,
            rank=1,
            return_pct=5.5,
            trade_value=2_500_000_000,
        )
    )
    session.flush()

    assert queries.leading_stocks(session, Market.US, DAY) == {
        energy: [queries.LeadingStock(xom.id, "XOM 이름", 5.5, 2_500_000_000, "USD", "XOM")]
    }


# --- briefing_macro ---


def _series(session: Session, code: str, order: int, **values: object) -> MacroSeries:
    fields: dict[str, object] = {
        "code": code,
        "name": code,
        "unit": "원",
        "adapter": "yahoo",
        "source_code": code,
        "frequency": "D",
        "display": "value",
        "sort_order": order,
    }
    series = MacroSeries(**(fields | values))
    session.add(series)
    session.flush()
    return series


def test_briefing_macro_uses_values_up_to_day(session: Session) -> None:
    # 설정의 순서(USD_KRW, KR_BOND_3Y, GOLD, WTI)를 따르고 화면 순서(`sort_order`)는 쓰지 않는다
    wti = _series(session, "WTI", 1)
    usd = _series(session, "USD_KRW", 2)
    bond = _series(session, "KR_BOND_3Y", 3, unit="%")
    _series(session, "GOLD", 4, is_active=False)  # 꺼진 지표는 뺀다
    _series(session, "VIX", 5)  # 국장 설정에 없는 지표
    for series, date, value in [
        (usd, dt.date(2026, 12, 28), 1_380.0),
        (usd, PREV, 1_400.0),
        (usd, DAY, 1_386.0),
        (usd, NEXT, 1_500.0),
        (bond, PREV, 2.83),
        (bond, DAY, 2.85),
        (wti, dt.date(2026, 12, 22), 72.0),
        (wti, dt.date(2026, 12, 23), 71.2),
    ]:
        session.add(MacroValue(series_id=series.id, date=date, value=value))
    session.flush()

    stats = queries.briefing_macro(session, Market.KR, DAY)

    assert [stat.series.code for stat in stats] == ["USD_KRW", "KR_BOND_3Y", "WTI"]
    assert (stats[0].date, stats[0].value) == (DAY, 1_386.0)
    assert stats[0].change is not None and round(stats[0].change, 2) == -1.0
    assert stats[1].in_points and round(stats[1].change or 0, 2) == 0.02
    assert (stats[2].date, stats[2].value) == (dt.date(2026, 12, 23), 71.2)  # 앞선 날짜의 값
    # 전날로 보면 그날까지의 값만 쓴다
    previous = queries.briefing_macro(session, Market.KR, PREV)
    assert (previous[0].date, previous[0].value) == (PREV, 1_400.0)
    assert (previous[1].date, previous[1].change) == (PREV, None)
    # 다음 날로 보면 그날 값이 최신이다
    assert queries.briefing_macro(session, Market.KR, NEXT)[0].value == 1_500.0


def test_briefing_macro_without_values_has_no_value(session: Session) -> None:
    usd = _series(session, "USD_KRW", 1)
    session.add(MacroValue(series_id=usd.id, date=DAY, value=1_386.0))
    session.flush()

    (stat,) = queries.briefing_macro(session, Market.KR, EMPTY)

    assert (stat.series.code, stat.date, stat.value, stat.change) == ("USD_KRW", None, None, None)
    assert queries.briefing_macro(session, Market.US, DAY) == []


# --- key_events ---


def test_key_events_includes_both_ends_in_date_order(session: Session) -> None:
    end = DAY + dt.timedelta(days=7)
    _event(session, "before", PREV)
    last = _event(session, "last", end, region="KR", note="국장")
    first = _event(session, "first", DAY)
    middle = _event(session, "middle", NEXT, category=EventCategory.MARKET)
    _event(session, "after", end + dt.timedelta(days=1))

    assert queries.key_events(session, DAY, end) == [first, middle, last]
    assert queries.key_events(session, EMPTY, EMPTY) == []


def test_key_events_skips_disabled_earnings_and_normal(session: Session) -> None:
    symbol = _symbol(session, "AAPL", Market.US)
    kept = _event(session, "FOMC", DAY, category=EventCategory.POLICY)
    _event(session, "off", DAY, is_active=False)
    _event(session, "earnings", DAY, category=EventCategory.EARNINGS, symbol_id=symbol.id)
    _event(session, "normal", DAY, importance=Importance.NORMAL)

    assert queries.key_events(session, DAY, DAY) == [kept]


# --- disclosures_between ---


def test_disclosures_between_includes_start_excludes_end_in_filing_order(session: Session) -> None:
    kst = dt.timezone(dt.timedelta(hours=9))
    start = dt.datetime(2026, 12, 30, 0, 0, tzinfo=kst)
    end = start + dt.timedelta(days=1)
    one, two = _symbol(session, "005930"), _symbol(session, "000660")
    _disclosure(session, one, "before", start - dt.timedelta(seconds=1))
    late = _disclosure(session, one, "late", end - dt.timedelta(seconds=1))
    first = _disclosure(session, two, "first", start)
    noon = _disclosure(session, one, "noon", start + dt.timedelta(hours=12))
    _disclosure(session, two, "end", end)

    found = queries.disclosures_between(session, Market.KR, start, end)

    assert found == [(first, two), (noon, one), (late, one)]
    assert queries.disclosures_between(session, Market.KR, end + dt.timedelta(days=1), end) == []
    assert queries.disclosures_between(session, Market.US, start, end) == []


def test_disclosures_between_only_active_watch_stocks(session: Session) -> None:
    stock = _symbol(session, "005930")
    etf = _symbol(session, "069500", kind=SymbolKind.ETF)
    unwatched = _symbol(session, "000660", is_watch=False)
    off = _symbol(session, "035420", is_active=False)
    kept = _disclosure(session, stock, "a", BASE)
    for index, symbol in enumerate((etf, unwatched, off)):
        _disclosure(session, symbol, f"x{index}", BASE)

    found = queries.disclosures_between(session, Market.KR, BASE, BASE + dt.timedelta(hours=1))

    assert found == [(kept, stock)]


def test_disclosures_between_same_filing_of_two_symbols_once(session: Session) -> None:
    goog, googl = _symbol(session, "GOOG", Market.US), _symbol(session, "GOOGL", Market.US)
    first = _disclosure(session, goog, "0001652044-26-000001", BASE)
    _disclosure(session, googl, "0001652044-26-000001", BASE)
    other = _disclosure(session, googl, "0001652044-26-000002", BASE + dt.timedelta(minutes=1))

    found = queries.disclosures_between(session, Market.US, BASE, BASE + dt.timedelta(hours=1))

    assert found == [(first, goog), (other, googl)]


# --- news_summaries ---


def test_news_summaries_of_that_day(session: Session) -> None:
    one, two, none = (_symbol(session, code) for code in ("005930", "000660", "035420"))
    for symbol, date, text in [(one, DAY, "당일"), (one, PREV, "전날"), (two, PREV, "전날만")]:
        session.add(
            NewsSummary(
                symbol_id=symbol.id,
                date=date,
                summary=text,
                sentiment=Sentiment.NEUTRAL,
                model="gemini-helium",
            )
        )
    session.flush()
    ids = [one.id, two.id, none.id]

    found = queries.news_summaries(session, ids, DAY)

    assert {symbol_id: summary.summary for symbol_id, summary in found.items()} == {one.id: "당일"}
    assert {s.summary for s in queries.news_summaries(session, ids, PREV).values()} == {
        "전날",
        "전날만",
    }
    assert queries.news_summaries(session, ids, EMPTY) == {}
    assert queries.news_summaries(session, [two.id], DAY) == {}
    assert queries.news_summaries(session, [], DAY) == {}


# --- market_briefing, last_ai_briefing_at ---


def test_market_briefing_of_that_day(session: Session) -> None:
    saved = _briefing(session, DAY, "AI 문장", BASE)
    _briefing(session, DAY, None, BASE, Market.US)

    found = queries.market_briefing(session, Market.KR, DAY)

    assert found is saved
    assert found is not None and found.created_at == BASE
    assert queries.market_briefing(session, Market.KR, PREV) is None
    assert queries.market_briefing(session, Market.KR, NEXT) is None


def test_last_ai_briefing_at_looks_only_before_the_day(session: Session) -> None:
    older = BASE - dt.timedelta(days=2)
    _briefing(session, dt.date(2026, 12, 28), "그제", older)
    _briefing(session, PREV, None, BASE - dt.timedelta(days=1))  # AI가 실패한 날
    _briefing(session, DAY, "오늘", BASE)
    _briefing(session, PREV, "미장", BASE + dt.timedelta(hours=5), Market.US)

    # 같은 날 다시 만들어도 그 날짜의 브리핑은 기준이 아니다
    assert queries.last_ai_briefing_at(session, Market.KR, DAY) == older
    assert queries.last_ai_briefing_at(session, Market.KR, NEXT) == BASE
    found = queries.last_ai_briefing_at(session, Market.KR, PREV)
    assert found == older and found is not None and found.tzinfo is dt.UTC


def test_last_ai_briefing_at_without_ai_briefing_is_none(session: Session) -> None:
    _briefing(session, PREV, None, BASE)
    _briefing(session, DAY, "오늘", BASE)

    assert queries.last_ai_briefing_at(session, Market.KR, DAY) is None
    assert queries.last_ai_briefing_at(session, Market.US, NEXT) is None


# --- finished_run_since ---


def test_finished_run_since_returns_last_finished_run(session: Session) -> None:
    _run(session, BASE - dt.timedelta(seconds=1), RunStatus.SUCCESS)  # 장 마감 전에 시작
    first = _run(session, BASE, RunStatus.SUCCESS)  # 그 시각에 시작한 것은 든다
    assert queries.finished_run_since(session, "collect_kr", BASE) == first

    partial = _run(
        session,
        BASE + dt.timedelta(hours=1),
        RunStatus.FAILED,
        "실패한 대상: KR:KOSDAQ, KR:flow:KOSPI\n알림 실패: telegram",
    )
    _run(session, BASE + dt.timedelta(hours=2), RunStatus.SUCCESS, job="collect_us")

    found = queries.finished_run_since(session, "collect_kr", BASE)

    assert found == partial
    assert queries.failed_targets(found) == {"KR:KOSDAQ", "KR:flow:KOSPI"}
    assert queries.finished_run_since(session, "collect_kr", BASE + dt.timedelta(hours=2)) is None


def test_finished_run_since_skips_unfinished_and_crashed_runs(session: Session) -> None:
    done = _run(session, BASE, RunStatus.SUCCESS)
    _run(session, BASE + dt.timedelta(hours=1), RunStatus.FAILED, "connection reset")  # 예외
    _run(session, BASE + dt.timedelta(hours=2), RunStatus.FAILED)  # 문구 없는 실패
    _run(session, BASE + dt.timedelta(hours=3), RunStatus.SKIPPED)
    _run(session, BASE + dt.timedelta(hours=4), RunStatus.RUNNING)

    assert queries.finished_run_since(session, "collect_kr", BASE) == done
    assert queries.finished_run_since(session, "collect_kr", BASE + dt.timedelta(minutes=1)) is None
    assert queries.finished_run_since(session, "collect_us", BASE) is None


def test_finished_run_since_skips_bars_only_runs(session: Session) -> None:
    # 종목 등록 뒤의 일봉만 받는 실행은 섹터 수집과 판정을 하지 않아 끝난 수집이 아니다
    note = queries.BARS_ONLY_NOTE
    _run(session, BASE, RunStatus.SUCCESS, note)
    assert queries.finished_run_since(session, "collect_kr", BASE) is None

    partial = _run(
        session, BASE + dt.timedelta(hours=1), RunStatus.FAILED, "실패한 대상: KR:theme:T01"
    )
    _run(session, BASE + dt.timedelta(hours=2), RunStatus.SUCCESS, f"알림 실패: telegram\n{note}")
    _run(session, BASE + dt.timedelta(hours=3), RunStatus.FAILED, f"실패한 대상: KR:005930\n{note}")

    # 뒤에 일봉만 받은 실행이 성공해도 실패 대상은 전체 수집의 것으로 읽는다
    found = queries.finished_run_since(session, "collect_kr", BASE)
    assert found == partial
    assert queries.failed_targets(found) == {"KR:theme:T01"}
    # 그 줄 전체가 같을 때만 건너뛴다
    last = _run(session, BASE + dt.timedelta(hours=4), RunStatus.SUCCESS, f"{note} 아님")
    assert queries.finished_run_since(session, "collect_kr", BASE) == last
