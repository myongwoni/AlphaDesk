"""뉴스, AI 요약, 실적 발표일, 마지막 성공 시각의 조회 함수 테스트."""

import datetime as dt

from sqlalchemy.orm import Session

from alpha_desk import queries
from alpha_desk.domain import EventCategory, Importance, Market, RunStatus, Sentiment, SymbolKind
from alpha_desk.models import CollectRun, Event, News, NewsSummary, Symbol

BASE = dt.datetime(2026, 12, 30, 0, 0, tzinfo=dt.UTC)
TODAY = dt.date(2026, 12, 30)


def _add_symbol(session: Session, code: str = "AAPL") -> Symbol:
    symbol = Symbol(
        market=Market.US,
        code=code,
        name=code,
        kind=SymbolKind.STOCK,
        currency="USD",
        is_watch=True,
    )
    session.add(symbol)
    session.flush()
    return symbol


def _add_news(session: Session, symbol: Symbol, key: str, published_at: dt.datetime) -> News:
    news = News(
        symbol_id=symbol.id,
        url=f"https://example.com/{key}",
        title=f"{symbol.code} {key}",
        publisher="example.com",
        published_at=published_at,
        snippet="",
        collected_at=published_at,
    )
    session.add(news)
    session.flush()
    return news


def _add_earnings(
    session: Session, symbol: Symbol | None, key: str, date: dt.date, **values: object
) -> Event:
    fields: dict[str, object] = {
        "source": "finnhub",
        "source_id": key,
        "date": date,
        "region": "US",
        "category": EventCategory.EARNINGS,
        "importance": Importance.HIGH,
        "title": f"{key} 실적 발표",
        "symbol_id": None if symbol is None else symbol.id,
    }
    event = Event(**(fields | values))
    session.add(event)
    session.flush()
    return event


def _add_run(session: Session, job: str, status: RunStatus, started_at: dt.datetime) -> None:
    session.add(
        CollectRun(
            job=job,
            started_at=started_at,
            finished_at=started_at + dt.timedelta(minutes=2),
            status=status,
        )
    )
    session.flush()


def test_recent_news_returns_latest_first_up_to_limit(session: Session) -> None:
    symbol, other = _add_symbol(session), _add_symbol(session, "MSFT")
    for hour in range(22):
        _add_news(session, symbol, f"n{hour}", BASE + dt.timedelta(hours=hour))
    _add_news(session, other, "late", BASE + dt.timedelta(days=1))

    news = queries.recent_news(session, symbol.id)

    assert len(news) == queries.NEWS_LIMIT == 20
    assert [item.url for item in news[:2]] == ["https://example.com/n21", "https://example.com/n20"]
    assert news[-1].url == "https://example.com/n2"
    assert news[0].published_at == BASE + dt.timedelta(hours=21)
    assert [item.url for item in queries.recent_news(session, symbol.id, limit=1)] == [
        "https://example.com/n21"
    ]


def test_recent_news_same_time_puts_later_stored_first(session: Session) -> None:
    symbol = _add_symbol(session)
    first = _add_news(session, symbol, "a", BASE)
    second = _add_news(session, symbol, "b", BASE)

    assert queries.recent_news(session, symbol.id) == [second, first]


def test_recent_news_without_news_is_empty(session: Session) -> None:
    assert queries.recent_news(session, _add_symbol(session).id) == []


def test_latest_summary_returns_latest_date(session: Session) -> None:
    symbol, other = _add_symbol(session), _add_symbol(session, "MSFT")
    for owner, day, sentiment in [
        (symbol, 29, Sentiment.NEGATIVE),
        (symbol, 30, Sentiment.POSITIVE),
        (symbol, 28, Sentiment.NEUTRAL),
        (other, 31, Sentiment.NEUTRAL),
    ]:
        session.add(
            NewsSummary(
                symbol_id=owner.id,
                date=dt.date(2026, 12, day),
                summary=f"{day}일 요약",
                sentiment=sentiment,
                model="gemini-helium",
            )
        )
    session.flush()

    summary = queries.latest_summary(session, symbol.id)

    assert summary is not None
    assert (summary.date, summary.summary) == (TODAY, "30일 요약")
    assert summary.sentiment == Sentiment.POSITIVE


def test_latest_summary_without_summary_is_none(session: Session) -> None:
    symbol = _add_symbol(session)
    _add_news(session, symbol, "a", BASE)

    assert queries.latest_summary(session, symbol.id) is None


def test_news_counts_includes_start_and_excludes_end(session: Session) -> None:
    symbol, other, empty = (_add_symbol(session, code) for code in ("AAPL", "MSFT", "NVDA"))
    end = BASE + dt.timedelta(days=2)
    _add_news(session, symbol, "before", BASE - dt.timedelta(seconds=1))
    _add_news(session, symbol, "start", BASE)
    _add_news(session, symbol, "inside", BASE + dt.timedelta(days=1))
    _add_news(session, symbol, "last", end - dt.timedelta(seconds=1))
    _add_news(session, symbol, "end", end)
    _add_news(session, other, "inside", BASE + dt.timedelta(hours=3))

    counts = queries.news_counts(session, [symbol.id, other.id, empty.id], BASE, end)

    assert counts == {symbol.id: 3, other.id: 1}
    assert queries.news_counts(session, [other.id], BASE, end) == {other.id: 1}
    assert queries.news_counts(session, [], BASE, end) == {}


def test_news_counts_accepts_other_timezone(session: Session) -> None:
    """화면은 한국 날짜의 0시를 넘긴다. 저장된 UTC 시각과 같은 순간으로 견준다."""
    symbol = _add_symbol(session)
    kst = dt.timezone(dt.timedelta(hours=9))
    start = dt.datetime(2026, 12, 29, 0, 0, tzinfo=kst)  # UTC 12월 28일 15:00
    _add_news(session, symbol, "before", dt.datetime(2026, 12, 28, 14, 59, tzinfo=dt.UTC))
    _add_news(session, symbol, "start", dt.datetime(2026, 12, 28, 15, 0, tzinfo=dt.UTC))

    counts = queries.news_counts(session, [symbol.id], start, start + dt.timedelta(days=2))

    assert counts == {symbol.id: 1}


def test_next_earnings_returns_earliest_from_as_of(session: Session) -> None:
    symbol, other, none = (_add_symbol(session, code) for code in ("AAPL", "MSFT", "NVDA"))
    _add_earnings(session, symbol, "AAPL:2027:2", dt.date(2027, 4, 28))
    nearest = _add_earnings(session, symbol, "AAPL:2027:1", dt.date(2027, 1, 27), note="장 마감 뒤")
    today = _add_earnings(session, other, "MSFT:2027:2", TODAY)

    found = queries.next_earnings(session, [symbol.id, other.id, none.id], TODAY)

    assert found == {symbol.id: nearest, other.id: today}
    assert found[symbol.id].note == "장 마감 뒤"
    assert queries.next_earnings(session, [other.id], TODAY) == {other.id: today}
    assert queries.next_earnings(session, [], TODAY) == {}


def test_next_earnings_skips_past_and_disabled_events(session: Session) -> None:
    symbol, other = _add_symbol(session), _add_symbol(session, "MSFT")
    _add_earnings(session, symbol, "AAPL:2026:4", TODAY - dt.timedelta(days=1))
    _add_earnings(session, symbol, "AAPL:2027:1", dt.date(2027, 1, 20), is_active=False)
    _add_earnings(
        session,
        symbol,
        "AAPL:2027:1b",
        dt.date(2027, 1, 22),
        is_active=False,
        disabled_by_user=True,
    )
    later = _add_earnings(session, symbol, "AAPL:2027:2", dt.date(2027, 4, 28))
    # 지난 것과 꺼진 것뿐인 종목은 결과에 없다
    _add_earnings(session, other, "MSFT:2026:4", TODAY - dt.timedelta(days=30))
    _add_earnings(session, other, "MSFT:2027:1", dt.date(2027, 1, 26), is_active=False)

    assert queries.next_earnings(session, [symbol.id, other.id], TODAY) == {symbol.id: later}


def test_next_earnings_ignores_other_categories_and_unlinked_events(session: Session) -> None:
    symbol = _add_symbol(session)
    _add_earnings(
        session, symbol, "FOMC:2027-01-27", dt.date(2027, 1, 27), category=EventCategory.POLICY
    )
    _add_earnings(session, None, "manual-1", dt.date(2027, 1, 28), source="manual")

    assert queries.next_earnings(session, [symbol.id], TODAY) == {}


def test_next_earnings_same_date_keeps_first_stored(session: Session) -> None:
    symbol = _add_symbol(session)
    first = _add_earnings(session, symbol, "AAPL:2027:1", dt.date(2027, 1, 27))
    _add_earnings(session, symbol, "manual-1", dt.date(2027, 1, 27), source="manual")

    assert queries.next_earnings(session, [symbol.id], TODAY) == {symbol.id: first}


def test_last_success_at_returns_latest_successful_start(session: Session) -> None:
    _add_run(session, "briefing_us", RunStatus.SUCCESS, BASE - dt.timedelta(days=2))
    _add_run(session, "briefing_us", RunStatus.SUCCESS, BASE - dt.timedelta(days=1))
    _add_run(session, "briefing_us", RunStatus.FAILED, BASE)
    _add_run(session, "briefing_us", RunStatus.SKIPPED, BASE + dt.timedelta(hours=1))
    _add_run(session, "briefing_kr", RunStatus.SUCCESS, BASE + dt.timedelta(hours=2))

    found = queries.last_success_at(session, "briefing_us")

    assert found == BASE - dt.timedelta(days=1)
    assert found is not None and found.tzinfo is dt.UTC


def test_last_success_at_without_success_is_none(session: Session) -> None:
    _add_run(session, "briefing_us", RunStatus.FAILED, BASE)
    _add_run(session, "briefing_us", RunStatus.RUNNING, BASE + dt.timedelta(hours=1))

    assert queries.last_success_at(session, "briefing_us") is None
    assert queries.last_success_at(session, "news") is None
