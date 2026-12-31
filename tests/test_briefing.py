"""브리핑 흐름. 가짜 `TextWriter`·`collect`와 임시 DB로만 시험한다(실제 호출 없음)."""

import datetime as dt
import json
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from alpha_desk import briefing, messages, settings
from alpha_desk.collectors import FormatChange, JobContext, JobResult
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    ErrorKind,
    EventCategory,
    FormatChangedError,
    Importance,
    Market,
    Message,
    NotSupportedError,
    RunStatus,
    Sentiment,
    SymbolKind,
    TemporaryError,
)
from alpha_desk.models import (
    CollectRun,
    Disclosure,
    Event,
    InvestorFlowDaily,
    MarketBriefing,
    News,
    NewsSummary,
    PriceDaily,
    Symbol,
)

NOW = dt.datetime(2026, 12, 30, 10, 0, tzinfo=dt.UTC)  # 한국시간 12-30(수) 19:00
DAY = dt.date(2026, 12, 30)  # 국장의 기대 거래일
PREV = dt.date(2026, 12, 29)  # 그 시각의 미장 기대 거래일(뉴욕 12-30 05:00)
KR_CLOSE = dt.datetime(2026, 12, 30, 7, 0, tzinfo=dt.UTC)  # 한국시간 12-30 16:00
MODEL = "gemini-helium"
AI_TEXT = "시장 문장이다."
# `kr` 픽스처만 있을 때의 수치 본문
KR_BODY = (
    "🇰🇷 국장 브리핑 · 2026-12-30 (수)\n"
    "\n"
    "📊 지수\n"
    "🔴 +10.00%  110.00  KOSPI\n"
    "\n"
    "🔥 주도 섹터 (20일 · 60일 수익률)\n"
    "주도 섹터 없음\n"
    "\n"
    "⚡ 당일 강세 섹터\n"
    "강세 섹터 없음"
)
NEWS_HEADING = "# 종목 뉴스\n\n"


class FakeWriter:
    """받은 글을 적어 두고 정해 둔 글을 돌려주는 가짜 `TextWriter`."""

    model = MODEL

    def __init__(self, reply: Any = None, error: AdapterError | None = None) -> None:
        # 글자가 아니면 JSON으로 바꿔 돌려준다
        self.reply = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
        self.error = error
        self.calls: list[tuple[str, str | None, Mapping[str, Any] | None]] = []

    def write(
        self, prompt: str, *, system: str | None = None, schema: Mapping[str, Any] | None = None
    ) -> str:
        self.calls.append((prompt, system, schema))
        if self.error is not None:
            raise self.error
        return self.reply

    @property
    def prompt(self) -> str:
        assert len(self.calls) == 1
        return self.calls[0][0]

    @property
    def news_lines(self) -> list[str]:
        """보낸 글의 `# 종목 뉴스` 아래 줄들."""
        return self.prompt.split(NEWS_HEADING, 1)[1].splitlines()


class FakeCollect:
    """`collect` 자리에 넣는 가짜. 부를 때마다 정해 둔 일을 차례로 하고 그 값을 돌려준다.

    정해 둔 것보다 많이 불리면 테스트가 실패한다.
    """

    def __init__(self, *steps: Callable[[], bool | None]) -> None:
        self.steps = list(steps)
        self.calls = 0

    def __call__(self) -> bool | None:
        self.calls += 1
        return self.steps.pop(0)()


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config, create_session_factory(engine))


def _make(
    context: JobContext,
    writer: FakeWriter | None = None,
    market: Market = Market.KR,
    now: dt.datetime = NOW,
    collect: FakeCollect | None = None,
) -> briefing.Briefing:
    """브리핑을 만든다. `collect`를 주지 않으면 수집을 부르는 순간 실패한다."""
    return briefing.make(context, market, now, writer, collect or FakeCollect())


def _add_symbol(session: Session, market: Market, code: str, name: str, **values: Any) -> Symbol:
    fields: dict[str, Any] = {
        "market": market,
        "code": code,
        "name": name,
        "kind": SymbolKind.STOCK,
        "currency": "KRW" if market == Market.KR else "USD",
        "is_watch": True,
    }
    symbol = Symbol(**(fields | values))
    session.add(symbol)
    session.commit()
    return symbol


def _add_index(session: Session, market: Market, code: str, name: str) -> Symbol:
    return _add_symbol(session, market, code, name, kind=SymbolKind.INDEX, is_watch=False)


def _add_bars(session: Session, symbol: Symbol, *bars: tuple[dt.date, float]) -> None:
    for date, close in bars:
        session.add(
            PriceDaily(
                symbol_id=symbol.id,
                date=date,
                open=close,
                high=close,
                low=close,
                close=close,
                volume=10,
            )
        )
    session.commit()


def _add_collect_run(
    session: Session,
    market: Market,
    started_at: dt.datetime,
    status: RunStatus = RunStatus.SUCCESS,
    failed: str | None = None,
) -> None:
    """수집 이력 한 건. `failed`를 주면 실패 대상을 남긴 실패다."""
    session.add(
        CollectRun(
            job=f"collect_{market.lower()}",
            started_at=started_at,
            finished_at=started_at + dt.timedelta(minutes=2),
            status=RunStatus.FAILED if failed else status,
            error_message=f"실패한 대상: {failed}" if failed else None,
        )
    )
    session.commit()


def _add_news(
    session: Session,
    symbol: Symbol,
    title: str,
    hours_ago: float = 1,
    snippet: str = "",
    key: str | None = None,
    collected_hours_ago: float | None = None,
) -> None:
    """뉴스 한 건. 수집 시각을 따로 주지 않으면 게시 시각과 같다."""
    collected = hours_ago if collected_hours_ago is None else collected_hours_ago
    session.add(
        News(
            symbol_id=symbol.id,
            url=f"https://example.com/{key or title}",
            title=title,
            publisher="example.com",
            published_at=NOW - dt.timedelta(hours=hours_ago),
            snippet=snippet,
            collected_at=NOW - dt.timedelta(hours=collected),
        )
    )
    session.commit()


def _add_briefing(
    session: Session,
    date: dt.date,
    ai_text: str | None,
    hours_ago: float,
    market: Market = Market.KR,
) -> None:
    session.add(
        MarketBriefing(
            market=market,
            date=date,
            body="앞선 본문",
            ai_text=ai_text,
            created_at=NOW - dt.timedelta(hours=hours_ago),
        )
    )
    session.commit()


def _add_disclosure(session: Session, symbol: Symbol, key: str, filed_at: dt.datetime) -> None:
    session.add(
        Disclosure(
            symbol_id=symbol.id,
            source="dart",
            source_id=key,
            title=f"공시 {key}",
            form_type=None,
            filed_at=filed_at,
            url=f"https://example.com/{key}",
        )
    )
    session.commit()


def _add_event(session: Session, title: str, date: dt.date, **values: Any) -> None:
    fields: dict[str, Any] = {
        "source": "manual",
        "source_id": title,
        "date": date,
        "region": "US",
        "category": EventCategory.DATA,
        "importance": Importance.HIGH,
        "title": title,
    }
    session.add(Event(**(fields | values)))
    session.commit()


def _item(code: str, summary: str = "요약 문장이다.", sentiment: str = "neutral") -> dict[str, str]:
    return {"code": code, "summary": summary, "sentiment": sentiment}


def _reply(*items: Any, text: Any = AI_TEXT) -> dict[str, Any]:
    """브리핑 문장과 종목 요약이 든 정상 응답."""
    return {"briefing": text, "stocks": list(items)}


def _summaries(session: Session) -> dict[tuple[str, dt.date], tuple[str, str, str]]:
    session.expire_all()
    rows = session.execute(
        select(Symbol.code, NewsSummary).join(NewsSummary, NewsSummary.symbol_id == Symbol.id)
    )
    return {(code, row.date): (row.summary, row.sentiment, row.model) for code, row in rows.all()}


def _stored(session: Session) -> dict[tuple[str, dt.date], tuple[str, str | None, dt.datetime]]:
    """저장된 브리핑. (시장, 날짜)별 (본문, AI 문장, 만든 시각)이다."""
    session.expire_all()
    return {
        (row.market, row.date): (row.body, row.ai_text, row.created_at)
        for row in session.scalars(select(MarketBriefing))
    }


def _lines(message: Message, heading: str) -> list[str]:
    """제목이 `heading`으로 시작하는 구역의 줄. 그런 구역이 없으면 빈 목록이다."""
    for section in message.sections:
        if (section.heading or "").startswith(heading):
            return list(section.lines)
    return []


def _failed_line(message: Message) -> str | None:
    """제목 아래의 `⚠️ 일부 수집 실패` 줄."""
    first = message.sections[0]
    return first.lines[0] if first.heading is None else None


@pytest.fixture
def kr(session: Session) -> Symbol:
    """브리핑을 만들 수 있는 국장. KOSPI의 그날 일봉과 장 마감 뒤에 끝난 수집 이력이 있다."""
    kospi = _add_index(session, Market.KR, "KOSPI", "KOSPI")
    _add_bars(session, kospi, (PREV, 100.0), (DAY, 110.0))
    _add_collect_run(session, Market.KR, NOW - dt.timedelta(hours=1))
    return kospi


@pytest.fixture
def us(session: Session) -> Symbol:
    """브리핑을 만들 수 있는 미장. 브리핑 날짜는 뉴욕 날짜인 12-29다."""
    spx = _add_index(session, Market.US, "SPX", "S&P 500")
    _add_bars(session, spx, (dt.date(2026, 12, 28), 5000.0), (PREV, 5050.0))
    _add_collect_run(session, Market.US, NOW - dt.timedelta(hours=1))
    return spx


@pytest.fixture
def samsung(session: Session, kr: Symbol) -> Symbol:
    """국장의 관심종목(주식) 하나. 그날의 일봉이 있다."""
    symbol = _add_symbol(session, Market.KR, "005930", "삼성전자")
    _add_bars(session, symbol, (PREV, 70_000), (DAY, 71_400))
    return symbol


# --- 수집 확인 ---


def test_make_with_finished_collect_run_does_not_collect(
    context: JobContext, session: Session, kr: Symbol
) -> None:
    collect = FakeCollect()

    made = _make(context, collect=collect)

    assert collect.calls == 0
    assert made.day == DAY
    assert made.result == JobResult(row_count=1)
    assert _stored(session) == {("KR", DAY): (KR_BODY, None, NOW)}


@pytest.mark.parametrize(("minutes", "collects"), [(-1, 1), (0, 0)])
def test_make_counts_only_runs_started_after_close(
    context: JobContext, session: Session, minutes: int, collects: int
) -> None:
    kospi = _add_index(session, Market.KR, "KOSPI", "KOSPI")
    _add_bars(session, kospi, (PREV, 100.0), (DAY, 110.0))
    # 장 마감(16:00) 전에 시작한 수집은 그날의 종가를 받은 것이 아니다
    _add_collect_run(session, Market.KR, KR_CLOSE + dt.timedelta(minutes=minutes))

    def run() -> bool:
        _add_collect_run(session, Market.KR, NOW)
        return True

    collect = FakeCollect(run)

    made = _make(context, collect=collect)

    assert (collect.calls, made.day) == (collects, DAY)


def test_make_without_run_collects_once(context: JobContext, session: Session) -> None:
    kospi = _add_index(session, Market.KR, "KOSPI", "KOSPI")
    # 다른 시장의 수집과 예외로 끝난 수집은 세지 않는다
    _add_collect_run(session, Market.US, NOW - dt.timedelta(hours=1))
    _add_collect_run(session, Market.KR, NOW - dt.timedelta(hours=1), RunStatus.FAILED)

    def run() -> bool:
        _add_bars(session, kospi, (PREV, 100.0), (DAY, 110.0))
        _add_collect_run(session, Market.KR, NOW)
        return True

    collect = FakeCollect(run)

    made = _make(context, collect=collect)

    assert collect.calls == 1
    assert (made.day, made.result.failed_targets) == (DAY, ())
    assert briefing.MARKET_PART in made.messages


def test_make_after_waiting_for_finished_run_does_not_run(
    context: JobContext, session: Session
) -> None:
    kospi = _add_index(session, Market.KR, "KOSPI", "KOSPI")
    _add_bars(session, kospi, (PREV, 100.0), (DAY, 110.0))

    def wait() -> bool:
        # 돌고 있던 수집이 기다리는 동안 끝났다
        _add_collect_run(session, Market.KR, NOW - dt.timedelta(minutes=10))
        return False

    collect = FakeCollect(wait)

    made = _make(context, collect=collect)

    assert (collect.calls, made.day) == (1, DAY)


def test_make_after_waiting_for_unusable_run_runs_once(
    context: JobContext, session: Session
) -> None:
    kospi = _add_index(session, Market.KR, "KOSPI", "KOSPI")
    _add_bars(session, kospi, (PREV, 100.0), (DAY, 110.0))

    def wait() -> bool:
        # 기다린 실행이 예외로 끝났다
        _add_collect_run(session, Market.KR, NOW - dt.timedelta(minutes=10), RunStatus.FAILED)
        return False

    def run() -> bool:
        _add_collect_run(session, Market.KR, NOW)
        return True

    collect = FakeCollect(wait, run)

    made = _make(context, collect=collect)

    assert (collect.calls, made.day) == (2, DAY)


@pytest.mark.parametrize("steps", [(True,), (False, True), (False, False), (None,), (False, None)])
def test_make_without_run_after_collect_fails_with_collect_target(
    context: JobContext, session: Session, steps: tuple[bool | None, ...]
) -> None:
    kospi = _add_index(session, Market.KR, "KOSPI", "KOSPI")
    _add_bars(session, kospi, (PREV, 100.0), (DAY, 110.0))
    # 실행한 수집이 예외로 끝나 쓸 이력이 남지 않는다. 실행은 한 번을 넘지 않고,
    # 기다리다 그만뒀으면(`None`) 다시 기다리지 않는다
    collect = FakeCollect(*(lambda ran=ran: ran for ran in steps))
    writer = FakeWriter(_reply())

    made = _make(context, writer, collect=collect)

    assert collect.calls == len(steps)
    assert made.result == JobResult(failed_targets=("KR:collect",))
    assert (made.day, made.messages) == (None, {})
    assert writer.calls == [] and _stored(session) == {}


# --- 지수와 날짜 ---


@pytest.mark.parametrize(
    ("market", "code", "target"),
    [(Market.KR, "KOSPI", "KR:KOSPI"), (Market.US, "SPX", "US:SPX")],
)
def test_make_benchmark_failure_ends_with_that_target(
    context: JobContext, session: Session, market: Market, code: str, target: str
) -> None:
    index = _add_index(session, market, code, code)
    _add_bars(session, index, (PREV, 100.0), (DAY, 110.0))
    _add_collect_run(session, market, NOW - dt.timedelta(hours=1), failed=f"{market}:AAA, {target}")
    writer = FakeWriter(_reply())

    made = _make(context, writer, market)

    assert made.result == JobResult(failed_targets=(target,))
    assert (made.day, made.messages) == (None, {})
    assert writer.calls == [] and _stored(session) == {}


def test_make_without_benchmark_bars_fails_with_that_target(
    context: JobContext, session: Session
) -> None:
    _add_index(session, Market.KR, "KOSPI", "KOSPI")
    _add_collect_run(session, Market.KR, NOW - dt.timedelta(hours=1))

    made = _make(context)

    assert made.result == JobResult(failed_targets=("KR:KOSPI",))
    assert made.day is None and _stored(session) == {}


def test_make_on_holiday_skips_as_success(
    context: JobContext, session: Session, kr: Symbol
) -> None:
    now = NOW + dt.timedelta(days=1)  # 12-31(목) 19:00. 지수의 마지막 일봉은 12-30이다
    _add_collect_run(session, Market.KR, now - dt.timedelta(hours=1))
    writer = FakeWriter(_reply())

    made = _make(context, writer, now=now)

    assert made.result == JobResult(notes=("브리핑 안 함: KR (지수 일봉 26/12/30, 기대 26/12/31)",))
    assert (made.day, made.messages) == (None, {})
    assert writer.calls == [] and _stored(session) == {}


def test_make_during_session_after_holiday_skips(context: JobContext, session: Session) -> None:
    # 12-28(월)이 휴장이고 12-29(화) 11:00에 손으로 실행했다. 지수에는 금요일과 오늘 장중의 봉뿐이다
    kospi = _add_index(session, Market.KR, "KOSPI", "KOSPI")
    _add_bars(session, kospi, (dt.date(2026, 12, 25), 100.0), (PREV, 110.0))
    now = dt.datetime(2026, 12, 29, 2, 0, tzinfo=dt.UTC)
    _add_collect_run(session, Market.KR, now - dt.timedelta(hours=1))
    writer = FakeWriter(_reply())

    made = _make(context, writer, now=now)

    # 휴장일(기대 거래일)의 날짜로 빈 브리핑을 만들지 않는다
    assert made.result == JobResult(notes=("브리핑 안 함: KR (지수 일봉 26/12/25, 기대 26/12/28)",))
    assert (made.day, made.messages) == (None, {})
    assert writer.calls == [] and _stored(session) == {}


def test_make_with_bars_only_after_expected_day_fails_with_benchmark(
    context: JobContext, session: Session
) -> None:
    kospi = _add_index(session, Market.KR, "KOSPI", "KOSPI")
    _add_bars(session, kospi, (DAY + dt.timedelta(days=1), 110.0))
    _add_collect_run(session, Market.KR, NOW - dt.timedelta(hours=1))

    assert _make(context).result == JobResult(failed_targets=("KR:KOSPI",))


def test_make_during_session_uses_expected_day(
    context: JobContext, session: Session, kr: Symbol
) -> None:
    # 12-31 11:00에 손으로 실행했다. 장중의 봉이 이미 있어도 끝난 거래일(12-30)의 것을 만든다
    _add_bars(session, kr, (dt.date(2026, 12, 31), 121.0))
    now = dt.datetime(2026, 12, 31, 2, 0, tzinfo=dt.UTC)

    made = _make(context, now=now)

    assert made.day == DAY
    assert list(_stored(session)) == [("KR", DAY)]
    assert _lines(made.messages[briefing.MARKET_PART], "📊 지수") == ["🔴 +10.00%  110.00  KOSPI"]


def test_make_us_morning_uses_new_york_date(context: JobContext, session: Session) -> None:
    spx = _add_index(session, Market.US, "SPX", "S&P 500")
    _add_bars(session, spx, (dt.date(2026, 12, 28), 5000.0), (PREV, 5050.0))
    apple = _add_symbol(session, Market.US, "AAPL", "Apple")
    _add_bars(session, apple, (dt.date(2026, 12, 28), 200.0), (PREV, 210.0))
    now = dt.datetime(2026, 12, 29, 23, 0, tzinfo=dt.UTC)  # 한국 12-30 08:00, 뉴욕 12-29 18:00
    # 07:30의 미국 수집. 뉴욕 장 마감(16:00) 뒤다
    _add_collect_run(session, Market.US, now - dt.timedelta(minutes=30))
    _add_news(session, apple, "Apple news", 20)
    # 이벤트의 "오늘"은 한국 날짜(12-30)다
    _add_event(session, "어제 발표", PREV)
    _add_event(session, "오늘 발표", DAY)
    writer = FakeWriter(_reply(_item("AAPL", "애플 소식이다.", Sentiment.POSITIVE)))

    made = _make(context, writer, Market.US, now)

    assert made.day == PREV
    assert writer.news_lines == ["## Apple (AAPL)", "1. Apple news"]
    # 종목 요약의 날짜는 브리핑 날짜다
    assert _summaries(session) == {("AAPL", PREV): ("애플 소식이다.", "positive", MODEL)}
    market_message = made.messages[briefing.MARKET_PART]
    assert market_message.title == "🇺🇸 미장 브리핑 · 2026-12-29 (화)"
    assert _lines(market_message, "📅 이벤트") == ["12-30 (수) 오늘 발표"]
    assert made.messages[briefing.WATCH_PART].title == "🇺🇸 미장 관심종목 · 2026-12-29 (화) · 1종목"


# --- 수집의 일부 실패 ---


@pytest.mark.parametrize(
    ("market", "failed", "market_line", "watch_line"),
    [
        (
            Market.KR,
            "KR:005930, KR:leading, KR:theme:T01, KR:flow:KOSPI, KR:KOSDAQ",
            "⚠️ 일부 수집 실패: 지수, 수급, 테마, 주도 섹터",
            "⚠️ 일부 수집 실패: 등락",
        ),
        (Market.KR, "KR:theme", "⚠️ 일부 수집 실패: 테마", None),
        (Market.KR, "KR:theme:남은 3개, KR:flow:KOSDAQ", "⚠️ 일부 수집 실패: 수급, 테마", None),
        # 섹터 수집을 통째로 하지 못하면 판정도 하지 못한 것이다
        (Market.KR, "KR:sectors", "⚠️ 일부 수집 실패: 테마, 주도 섹터", None),
        (Market.US, "US:sectors", "⚠️ 일부 수집 실패: 섹터, 주도 섹터", None),
        (
            Market.US,
            "US:IXIC, US:sectors, US:leading",
            "⚠️ 일부 수집 실패: 지수, 섹터, 주도 섹터",
            None,
        ),
        (Market.US, "US:AAPL", None, "⚠️ 일부 수집 실패: 등락"),
        # 관심종목이 아닌 종목(섹터 ETF, 주도주 후보, 꺼진 관심종목)의 일봉은 섹터 구역의 재료다
        (Market.KR, "KR:091160", "⚠️ 일부 수집 실패: 테마", None),
        (Market.US, "US:XLK, US:OFF", "⚠️ 일부 수집 실패: 섹터", None),
        (Market.US, "US:XLK, US:AAPL", "⚠️ 일부 수집 실패: 섹터", "⚠️ 일부 수집 실패: 등락"),
    ],
)
def test_make_writes_failed_targets_as_zones(
    context: JobContext,
    session: Session,
    market: Market,
    failed: str,
    market_line: str | None,
    watch_line: str | None,
) -> None:
    codes = {Market.KR: ("KOSPI", "KOSDAQ"), Market.US: ("SPX", "IXIC")}[market]
    for code in codes:
        _add_bars(session, _add_index(session, market, code, code), (PREV, 100.0), (DAY, 110.0))
    stock = _add_symbol(session, market, "005930" if market == Market.KR else "AAPL", "관심종목")
    _add_bars(session, stock, (PREV, 100.0), (DAY, 101.0))
    _add_symbol(session, market, "OFF", "꺼진 관심종목", is_active=False)
    _add_collect_run(session, market, NOW - dt.timedelta(hours=1), failed=failed)
    # 미장의 기대 거래일(12-29)보다 뒤의 봉이 있어 그날 것을 만든다
    made = _make(context, market=market)

    # 일부 실패만으로는 브리핑을 실패로 만들지 않는다
    assert made.result == JobResult(row_count=1)
    assert _failed_line(made.messages[briefing.MARKET_PART]) == market_line
    assert _failed_line(made.messages[briefing.WATCH_PART]) == watch_line
    # 저장하는 본문(AI에 보내는 글)에도 같은 줄이 든다
    ((body, _, _),) = _stored(session).values()
    assert (market_line in body) if market_line else ("수집 실패" not in body)


def test_make_failed_zone_without_values_says_failed(
    context: JobContext, session: Session, kr: Symbol
) -> None:
    samsung = _add_symbol(session, Market.KR, "005930", "삼성전자")  # 그날의 일봉이 없다
    _add_collect_run(session, Market.KR, NOW, failed="KR:flow:KOSPI, KR:005930")

    made = _make(context)

    assert _lines(made.messages[briefing.MARKET_PART], "💰 수급") == ["수집 실패"]
    watch = made.messages[briefing.WATCH_PART]
    assert watch.title.endswith("· 0종목")
    assert _lines(watch, "📈 등락") == ["수집 실패"]
    assert samsung.name not in messages.plain_text(watch)


def test_make_failed_sectors_say_failed_in_leading_and_strong_zones(
    context: JobContext, session: Session, kr: Symbol
) -> None:
    _add_collect_run(session, Market.KR, NOW, failed="KR:sectors")

    message = _make(context).messages[briefing.MARKET_PART]

    # 섹터 수집을 하지 못한 날은 `주도 섹터 없음`·`강세 섹터 없음`이 아니다
    assert _lines(message, "🔥 주도 섹터") == ["수집 실패"]
    assert _lines(message, "⚡ 당일 강세 섹터") == ["수집 실패"]


# --- 메시지의 재료 ---


def test_make_builds_market_message_from_that_day(
    context: JobContext, session: Session, kr: Symbol
) -> None:
    kosdaq = _add_index(session, Market.KR, "KOSDAQ", "KOSDAQ")
    _add_bars(session, kosdaq, (PREV, 900.0))  # 그날의 일봉이 없는 지수는 표에서 뺀다
    for symbol, foreign in ((kr, 321_000_000_000), (kosdaq, -42_000_000_000)):
        session.add(
            InvestorFlowDaily(
                symbol_id=symbol.id,
                date=DAY,
                foreign_net=foreign,
                institution_net=-foreign,
                individual_net=0,
            )
        )
    session.commit()
    # 이벤트는 오늘(한국 날짜)부터 7일 뒤까지의 핵심 이벤트다
    _add_event(session, "어제", PREV)
    _add_event(session, "오늘", DAY, note="한국시간 22:30")
    _add_event(session, "일반", DAY, importance=Importance.NORMAL)
    _add_event(session, "이레 뒤", DAY + dt.timedelta(days=7))
    _add_event(session, "여드레 뒤", DAY + dt.timedelta(days=8))

    made = _make(context)

    message = made.messages[briefing.MARKET_PART]
    assert message.title == "🇰🇷 국장 브리핑 · 2026-12-30 (수)"
    assert _lines(message, "📊 지수") == ["🔴 +10.00%  110.00  KOSPI"]
    assert _lines(message, "💰 수급") == [
        "  KOSPI  KOSDAQ",
        " +3,210    -420  외국인",
        " -3,210    +420  기관",
        "      0       0  개인",
    ]
    assert _lines(message, "📅 이벤트 (7일 이내)") == [
        "12-30 (수) 오늘 (한국시간 22:30)",
        "01-06 (수) 이레 뒤",
    ]
    # AI가 없으면 문장 자리에 없다고 적는다. 저장하는 본문에는 AI 구역이 없다
    assert _lines(message, "🤖 AI 요약") == ["AI 요약 없음"]
    ((body, ai_text, _),) = _stored(session).values()
    assert ai_text is None
    assert messages.plain_text(message) == body + "\n\n🤖 AI 요약\nAI 요약 없음"


def test_make_follows_table_emoji_setting(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    settings.put(session, "alert.table_emoji", False)
    session.commit()

    made = _make(context)

    assert _lines(made.messages[briefing.MARKET_PART], "📊 지수") == ["+10.00%  110.00  KOSPI"]
    assert _lines(made.messages[briefing.WATCH_PART], "📈 등락") == ["+2.00%  71,400  삼성전자"]


def test_make_watch_message_lists_all_quotes_and_stock_only_zones(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    etf = _add_symbol(session, Market.KR, "069500", "KODEX 200", kind=SymbolKind.ETF)
    _add_bars(session, etf, (PREV, 40_000), (DAY, 39_600))
    late = _add_symbol(session, Market.KR, "000660", "SK하이닉스")
    _add_bars(session, late, (PREV, 500_000))  # 그날의 일봉이 없으면 표에서 뺀다
    # 공시는 브리핑 날짜의 한국시간 0시부터 다음 날 0시 전까지 접수된 것이다
    midnight = dt.datetime(2026, 12, 29, 15, 0, tzinfo=dt.UTC)
    _add_disclosure(session, samsung, "전날 끝", midnight - dt.timedelta(seconds=1))
    _add_disclosure(session, samsung, "그날 처음", midnight)
    _add_disclosure(session, late, "그날 끝", midnight + dt.timedelta(hours=24, seconds=-1))
    _add_disclosure(session, samsung, "다음 날 처음", midnight + dt.timedelta(hours=24))
    _add_disclosure(session, etf, "ETF 공시", midnight + dt.timedelta(hours=1))
    # 실적 발표는 미장에만 싣는다
    _add_event(session, "실적", DAY, category=EventCategory.EARNINGS, symbol_id=samsung.id)
    _add_news(session, samsung, "삼성전자 소식")
    writer = FakeWriter(_reply(_item("005930", "수주 소식이 전해졌다.", "positive")))

    made = _make(context, writer)

    watch = made.messages[briefing.WATCH_PART]
    assert watch.title == "🇰🇷 국장 관심종목 · 2026-12-30 (수) · 2종목"
    assert [section.heading for section in watch.sections] == [
        "📈 등락 (등락률 · 종가)",
        "📢 신규 공시",
        "📰 뉴스 요약 (AI)",
    ]
    assert _lines(watch, "📈 등락") == [
        "🔴 +2.00%  71,400  삼성전자",
        "🔵 -1.00%  39,600  KODEX 200",
    ]
    assert _lines(watch, "📢 신규 공시") == ["삼성전자: 공시 그날 처음", "SK하이닉스: 공시 그날 끝"]
    assert _lines(watch, "📰 뉴스 요약") == ["👍 삼성전자: 수주 소식이 전해졌다."]


def test_make_us_watch_message_has_earnings_within_event_days(
    context: JobContext, session: Session, us: Symbol
) -> None:
    for code in ("AAPL", "MSFT", "NVDA"):
        symbol = _add_symbol(session, Market.US, code, code)
        _add_bars(session, symbol, (dt.date(2026, 12, 28), 100.0), (PREV, 101.0))
        days = {"AAPL": 7, "MSFT": 0, "NVDA": 8}[code]  # 오늘(한국 날짜 12-30)부터 센다
        _add_event(
            session,
            f"{code} 실적",
            DAY + dt.timedelta(days=days),
            category=EventCategory.EARNINGS,
            symbol_id=symbol.id,
            note="장 마감 뒤" if code == "AAPL" else None,
        )
    # 공시는 뉴욕 날짜(12-29)의 0시부터 24시간이다. 뉴욕 0시는 UTC 05:00이다
    midnight = dt.datetime(2026, 12, 29, 5, 0, tzinfo=dt.UTC)
    for key, filed_at in (
        ("전날 끝", midnight - dt.timedelta(seconds=1)),
        ("그날 처음", midnight),
        ("다음 날 처음", midnight + dt.timedelta(hours=24)),
    ):
        _add_disclosure(session, symbol, key, filed_at)

    made = _make(context, market=Market.US)

    watch = made.messages[briefing.WATCH_PART]
    assert _lines(watch, "📅 실적 발표 (7일 이내)") == [
        "12-30 (수) MSFT",
        "01-06 (수) AAPL (장 마감 뒤)",
    ]
    assert _lines(watch, "📢 신규 공시") == ["NVDA: 공시 그날 처음"]
    # 미장에는 수급 구역이 없다
    assert _lines(made.messages[briefing.MARKET_PART], "💰 수급") == []


def test_make_without_watchlist_has_no_watch_message(
    context: JobContext, session: Session, kr: Symbol
) -> None:
    _add_symbol(session, Market.KR, "005930", "삼성전자", is_watch=False)
    _add_symbol(session, Market.US, "AAPL", "Apple")

    made = _make(context)

    assert list(made.messages) == [briefing.MARKET_PART]


def test_make_without_any_bar_of_the_day_has_no_watch_message(
    context: JobContext, session: Session, kr: Symbol
) -> None:
    # 방금 등록해 그날의 일봉이 없는 종목뿐이면 `0종목` 메시지를 만들지 않는다
    symbol = _add_symbol(session, Market.KR, "005930", "삼성전자")
    _add_bars(session, symbol, (PREV, 70_000))

    made = _make(context)

    assert list(made.messages) == [briefing.MARKET_PART]


# --- AI에 보내는 글 ---


def test_make_calls_ai_once_with_body_and_stock_news_only(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    hynix = _add_symbol(session, Market.KR, "000660", "SK하이닉스")
    _add_news(session, samsung, "삼성전자 신제품 공개", 2, "새 제품을\n내놓았다.")
    _add_news(session, samsung, "삼성전자 실적 발표", 1)
    _add_news(session, hynix, "SK하이닉스 증설", 3, "공장을 늘린다.")
    _add_disclosure(session, samsung, "관심종목 요약에만 싣는 공시", NOW - dt.timedelta(hours=3))
    writer = FakeWriter(_reply(_item("005930"), _item("000660")))

    made = _make(context, writer)

    assert writer.prompt == (
        "# 시장 브리핑\n"
        "\n"
        f"{KR_BODY}\n"
        "\n"
        "# 종목 뉴스\n"
        "\n"
        "## 삼성전자 (005930)\n"
        "1. 삼성전자 실적 발표\n"
        "2. 삼성전자 신제품 공개\n"
        "   새 제품을 내놓았다.\n"
        "\n"
        "## SK하이닉스 (000660)\n"
        "1. SK하이닉스 증설\n"
        "   공장을 늘린다."
    )
    # 주소와 언론사, 관심종목 요약의 재료(등락, 공시)는 보내지 않는다
    for word in ("example.com", "71,400", "공시"):
        assert word not in writer.prompt
    assert writer.calls[0][2] == briefing.SCHEMA
    # 건수는 브리핑 1과 저장한 요약 수의 합이다
    assert made.result == JobResult(row_count=3, adapters=("gemini",))
    assert _stored(session) == {("KR", DAY): (KR_BODY, AI_TEXT, NOW)}
    assert _lines(made.messages[briefing.MARKET_PART], "🤖 AI 요약") == [AI_TEXT]


def test_make_schema_requires_briefing_and_lists_sentiments() -> None:
    assert briefing.SCHEMA["required"] == ["briefing", "stocks"]
    assert briefing.SCHEMA["properties"]["briefing"] == {"type": "string"}
    item = briefing.SCHEMA["properties"]["stocks"]["items"]
    assert item["properties"]["sentiment"]["enum"] == ["positive", "negative", "neutral"]
    assert item["required"] == ["code", "summary", "sentiment"]


def test_make_skips_other_market_etf_and_unwatched(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    others = [
        _add_symbol(session, Market.US, "AAPL", "Apple"),
        _add_symbol(session, Market.KR, "069500", "KODEX 200", kind=SymbolKind.ETF),
        _add_symbol(session, Market.KR, "000660", "SK하이닉스", is_watch=False),
        _add_symbol(session, Market.KR, "035420", "NAVER", is_active=False),
    ]
    for symbol in [samsung, *others]:
        _add_news(session, symbol, f"{symbol.name} 소식")
    writer = FakeWriter(_reply(_item("005930")))

    _make(context, writer)

    assert writer.news_lines == ["## 삼성전자 (005930)", "1. 삼성전자 소식"]


def test_make_limits_per_symbol_and_sends_same_title_once(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    for hour in range(1, 8):
        _add_news(session, samsung, f"기사 {hour}", hour)
    # 같은 제목은 최신 것만 남고 건수에 들지 않는다
    _add_news(session, samsung, "기사 1", 1.5, "오래된 요약문", key="dup")
    writer = FakeWriter(_reply(_item("005930")))

    _make(context, writer)

    assert writer.news_lines[1:] == [f"{n}. 기사 {n}" for n in range(1, 6)]


def test_make_follows_news_per_symbol_setting(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    settings.put(session, "briefing.news_per_symbol", 2)
    session.commit()
    for hour in range(1, 5):
        _add_news(session, samsung, f"기사 {hour}", hour)
    writer = FakeWriter(_reply(_item("005930")))

    _make(context, writer)

    assert writer.news_lines[1:] == ["1. 기사 1", "2. 기사 2"]


def test_make_cuts_snippet_to_300(context: JobContext, session: Session, samsung: Symbol) -> None:
    _add_news(session, samsung, "긴 기사", snippet="가" * 301)
    writer = FakeWriter(_reply(_item("005930")))

    _make(context, writer)

    assert writer.news_lines[-1] == "   " + "가" * 300


def test_make_without_news_still_calls_for_briefing(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "오래된 기사", 30)
    writer = FakeWriter(_reply())

    made = _make(context, writer)

    # 종목 뉴스가 없어도 브리핑 문장 때문에 부른다
    assert writer.prompt == f"# 시장 브리핑\n\n{KR_BODY}\n\n# 종목 뉴스\n\n없음"
    assert made.result == JobResult(row_count=1, adapters=("gemini",))
    assert _stored(session)[("KR", DAY)][1] == AI_TEXT
    assert _summaries(session) == {}


# --- 뉴스의 기준 시각 ---


def test_make_without_earlier_ai_briefing_uses_last_24_hours(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    # AI 문장이 없는 브리핑과 다른 시장의 브리핑은 기준이 아니다
    _add_briefing(session, PREV, None, 2)
    _add_briefing(session, PREV, "미장 문장", 2, Market.US)
    _add_news(session, samsung, "안쪽", 23.9)
    _add_news(session, samsung, "경계", 24)
    _add_news(session, samsung, "바깥", 25)
    writer = FakeWriter(_reply(_item("005930")))

    _make(context, writer)

    assert writer.news_lines[1:] == ["1. 안쪽"]


def test_make_uses_news_after_last_ai_briefing(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_briefing(session, dt.date(2026, 12, 25), "지난 문장", 72)
    _add_briefing(session, dt.date(2026, 12, 28), "직전 문장", 48)
    _add_briefing(session, PREV, None, 30)  # AI가 실패한 날의 브리핑
    _add_news(session, samsung, "뒤", 47)  # 24시간보다 오래됐어도 직전 AI 브리핑 뒤면 보낸다
    _add_news(session, samsung, "경계", 48)
    _add_news(session, samsung, "앞", 60)
    writer = FakeWriter(_reply(_item("005930")))

    _make(context, writer)

    assert writer.news_lines[1:] == ["1. 뒤"]


def test_make_selects_by_collected_at_and_orders_by_published_at(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_briefing(session, PREV, "직전 문장", 24)
    # 지난 브리핑 전에 게시됐지만 그 뒤에 수집된 기사는 아직 요약에 들지 않았다
    _add_news(session, samsung, "늦게 수집", 24.5, collected_hours_ago=12)
    _add_news(session, samsung, "처음 받은 3일 치", 70, collected_hours_ago=12)
    _add_news(session, samsung, "새 기사", 1)
    _add_news(session, samsung, "경계에 수집", 30, collected_hours_ago=24)
    _add_news(session, samsung, "이미 본 기사", 30, collected_hours_ago=25)
    writer = FakeWriter(_reply(_item("005930")))

    _make(context, writer)

    # 고르는 순서는 게시 시각 최신순이다
    assert writer.news_lines[1:] == ["1. 새 기사", "2. 늦게 수집", "3. 처음 받은 3일 치"]


def test_make_without_earlier_briefing_looks_back_by_collected_at(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "오래됐지만 방금 수집", 60, collected_hours_ago=1)
    _add_news(session, samsung, "오래전에 수집", 60, collected_hours_ago=25)
    writer = FakeWriter(_reply(_item("005930")))

    _make(context, writer)

    assert writer.news_lines[1:] == ["1. 오래됐지만 방금 수집"]


def test_make_same_day_rerun_after_ai_failure_sends_same_news(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_briefing(session, PREV, "직전 문장", 24)
    _add_news(session, samsung, "오늘 기사", 3)
    first = FakeWriter(error=TemporaryError("gemini", "write", "시간 초과"))
    second = FakeWriter(_reply(_item("005930")))

    _make(context, first)
    # 같은 날 다시 만들어도 기준은 앞선 날짜의 브리핑이다. 방금 만든 것으로 옮기지 않는다
    _make(context, second, now=NOW + dt.timedelta(hours=1))

    assert first.news_lines == second.news_lines == ["## 삼성전자 (005930)", "1. 오늘 기사"]


def test_make_leaves_news_collected_after_start_to_next_briefing(
    context: JobContext, session: Session, kr: Symbol, samsung: Symbol
) -> None:
    _add_news(session, samsung, "시작 전에 수집", 1)
    _add_news(session, samsung, "시작 시각에 수집", 0)
    # 수집을 기다리는 동안 들어온 기사. 만든 시각(작업 시작 시각)이 다음 브리핑의 기준이라
    # 오늘 실으면 내일 한 번 더 들어간다
    _add_news(session, samsung, "기다리는 동안 수집", 2, collected_hours_ago=-0.2)
    first = FakeWriter(_reply(_item("005930")))
    _make(context, first)
    next_day, next_now = DAY + dt.timedelta(days=1), NOW + dt.timedelta(days=1)
    _add_bars(session, kr, (next_day, 111.0))
    _add_collect_run(session, Market.KR, next_now - dt.timedelta(hours=1))
    second = FakeWriter(_reply(_item("005930")))

    _make(context, second, now=next_now)

    assert first.news_lines[1:] == ["1. 시작 시각에 수집", "2. 시작 전에 수집"]
    assert second.news_lines[1:] == ["1. 기다리는 동안 수집"]


@pytest.mark.parametrize("value", [0, -1, True, 2.5, "5", None])
def test_make_wrong_news_per_symbol_is_ai_failure_without_calling(
    context: JobContext, session: Session, samsung: Symbol, value: Any
) -> None:
    settings.put(session, "briefing.news_per_symbol", value)
    session.commit()
    _add_news(session, samsung, "기사")
    writer = FakeWriter(_reply(_item("005930")))

    made = _make(context, writer)

    # 실행 전체를 끝내지 않는다. 수치만으로 저장하고 메시지를 만들며 작업은 실패로 남는다
    assert writer.calls == [] and _summaries(session) == {}
    assert made.result == JobResult(
        row_count=1,
        failed_targets=("gemini",),
        notes=(
            f"AI 요약 실패: 설정 briefing.news_per_symbol는 1 이상의 정수여야 합니다: {value!r}",
        ),
    )
    assert _stored(session) == {("KR", DAY): (KR_BODY, None, NOW)}
    assert list(made.messages) == [briefing.MARKET_PART, briefing.WATCH_PART]
    assert _lines(made.messages[briefing.MARKET_PART], "🤖 AI 요약") == ["AI 요약 없음"]


# --- AI 미설정 ---


def test_make_without_writer_is_success_with_numbers_only(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "기사")

    made = _make(context, None)

    assert made.result == JobResult(row_count=1)
    assert _stored(session) == {("KR", DAY): (KR_BODY, None, NOW)}
    assert _summaries(session) == {}
    assert _lines(made.messages[briefing.MARKET_PART], "🤖 AI 요약") == ["AI 요약 없음"]
    assert _lines(made.messages[briefing.WATCH_PART], "📰 뉴스 요약") == []


# --- 검증 ---


def test_make_drops_only_invalid_items(context: JobContext, session: Session, us: Symbol) -> None:
    codes = ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "META"]
    for code in codes:
        _add_news(session, _add_symbol(session, Market.US, code, code), f"{code} news")
    writer = FakeWriter(
        _reply(
            _item("AAPL", "가" * 120, "positive"),  # 120자는 받는다
            _item("GOOG"),  # 보내지 않은 코드
            _item("AAPL", "두 번째 요약"),  # 두 번째로 나온 코드
            _item("MSFT", sentiment="bullish"),
            _item("NVDA", "   "),
            _item("TSLA", "가" * 121),
            {"summary": "코드가 없다", "sentiment": "neutral"},
            "글자",
            _item("AMZN", "  앞뒤 공백은 뗀다.  ", "negative"),
            _item("META", "첫 줄이다.\n둘째  줄이다.", "neutral"),
        )
    )

    made = _make(context, writer, Market.US)

    assert _summaries(session) == {
        ("AAPL", PREV): ("가" * 120, "positive", MODEL),
        ("AMZN", PREV): ("앞뒤 공백은 뗀다.", "negative", MODEL),
        # 메시지의 한 줄이라 줄바꿈은 한 칸으로 접는다
        ("META", PREV): ("첫 줄이다. 둘째 줄이다.", "neutral", MODEL),
    }
    assert made.result.row_count == 4
    assert made.result.notes == (
        "AI 요약 버림: GOOG(보내지 않은 코드), AAPL(같은 코드 중복), "
        "MSFT(정해지지 않은 sentiment), NVDA(빈 요약), TSLA(120자 초과), "
        "?(코드 없음), ?(코드 없음)",
    )
    # 항목만 버린 것은 실패가 아니다
    result = made.result
    assert (result.failed_targets, result.error_kind, result.raw_response) == ((), None, None)


def test_make_duplicate_after_dropped_first_is_dropped(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "기사")
    writer = FakeWriter(_reply(_item("005930", ""), _item("005930")))

    made = _make(context, writer)

    assert _summaries(session) == {}
    assert made.result.row_count == 1
    assert made.result.notes == ("AI 요약 버림: 005930(빈 요약), 005930(같은 코드 중복)",)


@pytest.mark.parametrize(
    ("reply", "cause"),
    [
        ("JSON이 아닌 글", "받은 글이 JSON이 아닙니다"),
        ([], "받은 글에 briefing 문장이 없습니다"),
        ({"stocks": [_item("005930")]}, "받은 글에 briefing 문장이 없습니다"),
        (_reply(_item("005930"), text="  \n"), "받은 글에 briefing 문장이 없습니다"),
        (_reply(_item("005930"), text=None), "받은 글에 briefing 문장이 없습니다"),
        (_reply(_item("005930"), text=["문장"]), "받은 글에 briefing 문장이 없습니다"),
        (_reply(_item("005930"), text="가" * 601), "briefing이 600자를 넘습니다(601자)"),
    ],
)
def test_make_unusable_reply_discards_all_and_still_makes_messages(
    context: JobContext, session: Session, samsung: Symbol, reply: Any, cause: str
) -> None:
    _add_news(session, samsung, "기사")
    writer = FakeWriter(reply)

    made = _make(context, writer)

    # 종목 요약이 멀쩡해도 함께 버린다
    assert _summaries(session) == {}
    result = made.result
    assert result.row_count == 1
    assert result.failed_targets == ("gemini",)
    assert result.adapters == ("gemini",)
    assert result.error_kind == ErrorKind.FORMAT_CHANGED
    assert result.raw_response == writer.reply[:2000]
    assert result.format_changes == (FormatChange("gemini", cause),)
    assert result.notes == (f"AI 요약 실패: {cause}",)
    # 수치만으로 저장하고 메시지를 만든다
    assert _stored(session) == {("KR", DAY): (KR_BODY, None, NOW)}
    assert _lines(made.messages[briefing.MARKET_PART], "🤖 AI 요약") == ["AI 요약 없음"]
    assert _lines(made.messages[briefing.WATCH_PART], "📰 뉴스 요약") == []
    assert len(writer.calls) == 1  # 다시 부르지 않는다


def test_make_accepts_600_char_briefing_and_strips_it(
    context: JobContext, session: Session, kr: Symbol
) -> None:
    made = _make(context, FakeWriter(_reply(text="  " + "가" * 600 + "\n")))

    assert made.result.failed_targets == ()
    assert _stored(session)[("KR", DAY)][1] == "가" * 600


def test_make_unusable_reply_cuts_raw_response(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "기사")

    made = _make(context, FakeWriter({"briefing": "가" * 5000}))

    # 다른 경로의 원본 응답처럼 2,000자에서 자른다. 받은 글은 이력의 문구에 싣지 않는다
    assert made.result.raw_response == ('{"briefing": "' + "가" * 5000)[:2000]
    assert "가" not in "".join(made.result.notes)


@pytest.mark.parametrize(
    "reply",
    [
        {"briefing": AI_TEXT},
        {"briefing": AI_TEXT, "stocks": None},
        {"briefing": AI_TEXT, "stocks": {"code": "005930"}},
        {"briefing": AI_TEXT, "stocks": "005930"},
    ],
)
def test_make_stocks_not_a_list_drops_only_summaries(
    context: JobContext, session: Session, samsung: Symbol, reply: Any
) -> None:
    _add_news(session, samsung, "기사")

    made = _make(context, FakeWriter(reply))

    # 브리핑 문장은 쓰고 종목 요약만 버린다. 실패가 아니다
    assert made.result == JobResult(
        row_count=1, adapters=("gemini",), notes=("AI 요약 버림: stocks가 목록이 아님",)
    )
    assert _stored(session)[("KR", DAY)][1] == AI_TEXT
    assert _summaries(session) == {}


def test_make_empty_stocks_saves_only_briefing(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "기사")

    made = _make(context, FakeWriter(_reply()))

    assert _summaries(session) == {}
    assert made.result == JobResult(row_count=1, adapters=("gemini",))


# --- 저장과 다시 실행 ---


@pytest.mark.parametrize(
    "make_writer",
    [
        lambda: None,
        lambda: FakeWriter(
            _reply(_item("005930", "다시 쓴 요약", "positive"), text="다시 쓴 문장")
        ),
        lambda: FakeWriter(error=TemporaryError("gemini", "write", "시간 초과")),
    ],
)
def test_make_rerun_with_stored_ai_text_does_not_call_ai(
    context: JobContext,
    session: Session,
    samsung: Symbol,
    make_writer: Callable[[], FakeWriter | None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_news(session, samsung, "기사")
    _make(context, FakeWriter(_reply(_item("005930", "처음 요약"), text="처음 문장")))
    _add_bars(session, _add_index(session, Market.KR, "KOSDAQ", "KOSDAQ"), (PREV, 900), (DAY, 891))
    _add_news(session, samsung, "그 뒤의 기사", 0)
    # 부르지 않으므로 지시문 파일도 읽지 않는다
    monkeypatch.setattr(briefing, "PROMPT_PATH", tmp_path / "없는 파일.md")
    writer = make_writer()

    made = _make(context, writer, now=NOW + dt.timedelta(hours=1))

    # 문장이 바뀌면 이미 보낸 메시지와 달라진다. 저장된 문장과 요약을 그대로 쓴다(성공)
    assert writer is None or writer.calls == []
    assert made.result == JobResult(row_count=1)
    ((body, ai_text, created_at),) = _stored(session).values()
    assert "🔵  -1.00%  891.00  KOSDAQ" in body  # 본문은 늘 덮어쓴다
    assert (ai_text, created_at) == ("처음 문장", NOW)
    assert _summaries(session) == {("005930", DAY): ("처음 요약", "neutral", MODEL)}
    assert _lines(made.messages[briefing.MARKET_PART], "🤖 AI 요약") == ["처음 문장"]
    assert _lines(made.messages[briefing.WATCH_PART], "📰 뉴스 요약") == ["➖ 삼성전자: 처음 요약"]


def test_make_ai_text_after_failed_first_run_sets_created_at(
    context: JobContext, session: Session, kr: Symbol
) -> None:
    later = NOW + dt.timedelta(hours=1)

    _make(context, FakeWriter(error=TemporaryError("gemini", "write", "시간 초과")))
    assert _stored(session) == {("KR", DAY): (KR_BODY, None, NOW)}
    _make(context, FakeWriter(_reply()), now=later)

    assert _stored(session) == {("KR", DAY): (KR_BODY, AI_TEXT, later)}


def test_make_next_day_adds_rows(
    context: JobContext, session: Session, kr: Symbol, samsung: Symbol
) -> None:
    _add_news(session, samsung, "기사")
    _make(context, FakeWriter(_reply(_item("005930"))))
    # 다음 날(12-31)의 일봉과 수집
    next_day, next_now = DAY + dt.timedelta(days=1), NOW + dt.timedelta(days=1)
    _add_bars(session, samsung, (next_day, 72_000))
    _add_bars(session, kr, (next_day, 111.0))
    _add_collect_run(session, Market.KR, next_now - dt.timedelta(hours=1))
    _add_news(session, samsung, "다음 날 기사", -20)

    writer = FakeWriter(_reply(_item("005930")))
    _make(context, writer, now=next_now)

    # 어제 브리핑 뒤에 수집된 뉴스만 보낸다
    assert writer.news_lines[1:] == ["1. 다음 날 기사"]
    assert {date for _, date in _summaries(session)} == {DAY, next_day}
    assert list(_stored(session)) == [("KR", DAY), ("KR", next_day)]


# --- 어댑터 오류 ---


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (TemporaryError("gemini", "write", "HTTP 429 quota"), ErrorKind.TEMPORARY),
        (TemporaryError("gemini", "write", "시간 초과"), ErrorKind.TEMPORARY),
        (AuthError("gemini", "write", "HTTP 401"), ErrorKind.AUTH),
        (NotSupportedError("gemini", "write", "HTTP 400 safety", "원본"), ErrorKind.NOT_SUPPORTED),
        (FormatChangedError("gemini", "write", "모양이 다름", "원본"), ErrorKind.FORMAT_CHANGED),
    ],
)
def test_make_adapter_error_is_failed_target_but_still_makes_messages(
    context: JobContext, session: Session, samsung: Symbol, error: AdapterError, kind: ErrorKind
) -> None:
    _add_news(session, samsung, "기사")
    writer = FakeWriter(error=error)

    made = _make(context, writer)

    assert _summaries(session) == {}
    result = made.result
    assert result.row_count == 1
    assert result.failed_targets == ("gemini",)
    assert result.adapters == ("gemini",)
    assert result.error_kind == kind
    # 수집 이력에서 원인을 볼 수 있게 어댑터가 만든 원인 문구를 남긴다
    assert result.notes == (f"AI 요약 실패: {error.cause}",)
    # 원본 응답과 형식 변경은 형식 변경 오류에서만 싣는다
    if kind == ErrorKind.FORMAT_CHANGED:
        assert result.raw_response == "원본"
        assert result.format_changes == (FormatChange("gemini", "모양이 다름"),)
    else:
        assert result.raw_response is None
        assert result.format_changes == ()
    # 수치만으로 저장하고 두 메시지를 만든다. 다시 부르지 않는다
    assert _stored(session) == {("KR", DAY): (KR_BODY, None, NOW)}
    assert list(made.messages) == [briefing.MARKET_PART, briefing.WATCH_PART]
    assert _lines(made.messages[briefing.MARKET_PART], "🤖 AI 요약") == ["AI 요약 없음"]
    assert len(writer.calls) == 1


# --- 지시문과 로그 ---


def test_make_reads_prompt_file_every_run(
    context: JobContext,
    session: Session,
    samsung: Symbol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "briefing.md"
    monkeypatch.setattr(briefing, "PROMPT_PATH", path)
    _add_news(session, samsung, "기사")
    writer = FakeWriter("깨진 글")  # AI 문장이 저장되지 않아 다시 실행하면 한 번 더 부른다

    path.write_text("첫 지시문", encoding="utf-8")
    _make(context, writer)
    path.write_text("고친 지시문", encoding="utf-8")
    _make(context, writer)

    assert [system for _, system, _ in writer.calls] == ["첫 지시문", "고친 지시문"]


@pytest.mark.parametrize("text", ["", " \n\t\n"])
def test_make_empty_prompt_file_is_ai_failure_without_calling(
    context: JobContext,
    session: Session,
    samsung: Symbol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
) -> None:
    path = tmp_path / "briefing.md"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(briefing, "PROMPT_PATH", path)
    _add_news(session, samsung, "기사")
    writer = FakeWriter(_reply(_item("005930")))

    made = _make(context, writer)

    # 실행 전체를 끝내지 않는다. 수치만으로 저장하고 메시지를 만들며 작업은 실패로 남는다
    assert writer.calls == [] and _summaries(session) == {}
    assert made.result == JobResult(
        row_count=1,
        failed_targets=("gemini",),
        notes=("AI 요약 실패: 지시문 파일이 비어 있습니다: prompts/briefing.md",),
    )
    assert _stored(session) == {("KR", DAY): (KR_BODY, None, NOW)}
    assert list(made.messages) == [briefing.MARKET_PART, briefing.WATCH_PART]


def test_make_empty_prompt_file_without_writer_is_not_read(
    context: JobContext, kr: Symbol, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(briefing, "PROMPT_PATH", tmp_path / "없는 파일.md")

    assert _make(context, None).result == JobResult(row_count=1)


def test_prompt_file_asks_briefing_and_stock_summaries() -> None:
    text = briefing.PROMPT_PATH.read_text(encoding="utf-8")

    assert briefing.PROMPT_PATH.name == "briefing.md"
    assert briefing.PROMPT_PATH.parent.name == "prompts"
    for word in ("stocks", "code", "summary", "sentiment", "positive", "negative", "neutral"):
        assert word in text
    assert "120자" in text
    # 브리핑 문장의 길이와 쓰는 법(메시지 명세 4절)
    for word in ("briefing", "3~5문장", "400자 안팎", "600자", "모두 나열하지 않고"):
        assert word in text
    # 보내는 글의 두 제목과 뉴스가 없을 때의 글자를 지시문이 알고 있다
    for word in ("# 시장 브리핑", "# 종목 뉴스", briefing.NO_NEWS_TEXT):
        assert word in text
    assert "매수·매도 의견" in text and "예상하지 않는다" in text


def test_make_does_not_log_sent_or_received_text(
    context: JobContext, session: Session, samsung: Symbol, caplog: pytest.LogCaptureFixture
) -> None:
    _add_news(session, samsung, "비밀스러운 제목", snippet="비밀스러운 요약문")
    caplog.set_level(logging.DEBUG)

    # AI 문장이 저장되면 그 날짜에는 다시 부르지 않으므로 성공하는 실행을 마지막에 둔다
    writers = [
        FakeWriter("받은 글이지만 JSON이 아니다"),
        FakeWriter(error=TemporaryError("gemini", "write", "HTTP 503")),
        FakeWriter(_reply(_item("005930", "받은 요약"), text="받은 문장")),
    ]
    for writer in writers:
        _make(context, writer)
    assert [len(writer.calls) for writer in writers] == [1, 1, 1]

    # 보낸 글(수치 본문, 뉴스)과 받은 글은 로그에 없다
    for word in ("비밀스러운", "받은 요약", "받은 문장", "받은 글이지만", "110.00", "주도 섹터"):
        assert word not in caplog.text
    assert "HTTP 503" in caplog.text
