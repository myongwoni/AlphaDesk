"""뉴스 요약. 가짜 `TextWriter`와 임시 DB로만 시험한다(실제 호출 없음)."""

import datetime as dt
import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from alpha_desk import briefing, settings
from alpha_desk.collectors import FormatChange, JobContext
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    ErrorKind,
    FormatChangedError,
    Market,
    NotSupportedError,
    RunStatus,
    Sentiment,
    SymbolKind,
    TemporaryError,
)
from alpha_desk.models import CollectRun, News, NewsSummary, Symbol

NOW = dt.datetime(2026, 12, 30, 10, 0, tzinfo=dt.UTC)  # 한국시간 12-30 19:00
MODEL = "gemini-helium"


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


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config, create_session_factory(engine))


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


def _add_run(session: Session, job: str, status: RunStatus, hours_ago: float) -> None:
    started = NOW - dt.timedelta(hours=hours_ago)
    session.add(
        CollectRun(
            job=job,
            started_at=started,
            finished_at=started + dt.timedelta(minutes=2),
            status=status,
        )
    )
    session.commit()


def _item(code: str, summary: str = "요약 문장이다.", sentiment: str = "neutral") -> dict[str, str]:
    return {"code": code, "summary": summary, "sentiment": sentiment}


def _summaries(session: Session) -> dict[tuple[str, dt.date], tuple[str, str, str]]:
    rows = session.execute(
        select(Symbol.code, NewsSummary).join(NewsSummary, NewsSummary.symbol_id == Symbol.id)
    )
    return {(code, row.date): (row.summary, row.sentiment, row.model) for code, row in rows.all()}


@pytest.fixture
def samsung(session: Session) -> Symbol:
    return _add_symbol(session, Market.KR, "005930", "삼성전자")


# --- 보내는 글 ---


def test_summarize_news_sends_only_symbols_and_news(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    hynix = _add_symbol(session, Market.KR, "000660", "SK하이닉스")
    _add_news(session, samsung, "삼성전자 신제품 공개", 2, "새 제품을\n내놓았다.")
    _add_news(session, samsung, "삼성전자 실적 발표", 1)
    _add_news(session, hynix, "SK하이닉스 증설", 3, "공장을 늘린다.")
    writer = FakeWriter({"stocks": [_item("005930"), _item("000660")]})

    result = briefing.summarize_news(context, Market.KR, NOW, writer)

    assert writer.prompt == (
        "## 삼성전자 (005930)\n"
        "1. 삼성전자 실적 발표\n"
        "2. 삼성전자 신제품 공개\n"
        "   새 제품을 내놓았다.\n"
        "\n"
        "## SK하이닉스 (000660)\n"
        "1. SK하이닉스 증설\n"
        "   공장을 늘린다."
    )
    # 주소와 언론사는 보내지 않는다
    assert "example.com" not in writer.prompt
    assert writer.calls[0][2] == briefing.SCHEMA
    assert result.row_count == 2
    assert result.adapters == ("gemini",)
    assert (result.failed_targets, result.error_kind, result.notes) == ((), None, ())


def test_summarize_news_schema_lists_sentiments() -> None:
    item = briefing.SCHEMA["properties"]["stocks"]["items"]
    assert item["properties"]["sentiment"]["enum"] == ["positive", "negative", "neutral"]
    assert item["required"] == ["code", "summary", "sentiment"]


def test_summarize_news_skips_other_market_etf_and_unwatched(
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
    writer = FakeWriter({"stocks": [_item("005930")]})

    briefing.summarize_news(context, Market.KR, NOW, writer)

    assert writer.prompt == "## 삼성전자 (005930)\n1. 삼성전자 소식"


def test_summarize_news_limits_per_symbol_and_sends_same_title_once(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    for hour in range(1, 8):
        _add_news(session, samsung, f"기사 {hour}", hour)
    # 같은 제목은 최신 것만 남고 건수에 들지 않는다
    _add_news(session, samsung, "기사 1", 1.5, "오래된 요약문", key="dup")
    writer = FakeWriter({"stocks": [_item("005930")]})

    briefing.summarize_news(context, Market.KR, NOW, writer)

    assert writer.prompt.splitlines()[1:] == [f"{n}. 기사 {n}" for n in range(1, 6)]


def test_summarize_news_follows_news_per_symbol_setting(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    settings.put(session, "briefing.news_per_symbol", 2)
    session.commit()
    for hour in range(1, 5):
        _add_news(session, samsung, f"기사 {hour}", hour)
    writer = FakeWriter({"stocks": [_item("005930")]})

    briefing.summarize_news(context, Market.KR, NOW, writer)

    assert writer.prompt.splitlines()[1:] == ["1. 기사 1", "2. 기사 2"]


def test_summarize_news_cuts_snippet_to_300(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "긴 기사", snippet="가" * 301)
    writer = FakeWriter({"stocks": [_item("005930")]})

    briefing.summarize_news(context, Market.KR, NOW, writer)

    assert writer.prompt.splitlines()[-1] == "   " + "가" * 300


# --- 기준 시각 ---


def test_summarize_news_without_success_uses_last_24_hours(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    # 실패한 실행과 다른 시장의 성공은 기준이 아니다
    _add_run(session, "briefing_kr", RunStatus.FAILED, 2)
    _add_run(session, "briefing_us", RunStatus.SUCCESS, 2)
    _add_news(session, samsung, "안쪽", 23.9)
    _add_news(session, samsung, "경계", 24)
    _add_news(session, samsung, "바깥", 25)
    writer = FakeWriter({"stocks": [_item("005930")]})

    briefing.summarize_news(context, Market.KR, NOW, writer)

    assert writer.prompt.splitlines()[1:] == ["1. 안쪽"]


def test_summarize_news_uses_news_after_last_success(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_run(session, "briefing_kr", RunStatus.SUCCESS, 72)
    _add_run(session, "briefing_kr", RunStatus.SUCCESS, 48)
    _add_run(session, "briefing_kr", RunStatus.RUNNING, 0)  # 지금 도는 실행
    _add_news(session, samsung, "뒤", 47)  # 24시간보다 오래됐어도 마지막 성공 뒤면 보낸다
    _add_news(session, samsung, "경계", 48)
    _add_news(session, samsung, "앞", 60)
    writer = FakeWriter({"stocks": [_item("005930")]})

    briefing.summarize_news(context, Market.KR, NOW, writer)

    assert writer.prompt.splitlines()[1:] == ["1. 뒤"]


def test_summarize_news_selects_by_collected_at_and_orders_by_published_at(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_run(session, "briefing_kr", RunStatus.SUCCESS, 24)
    # 지난 요약 전에 게시됐지만 그 뒤에 수집된 기사는 아직 요약에 들지 않았다
    _add_news(session, samsung, "늦게 수집", 24.5, collected_hours_ago=12)
    _add_news(session, samsung, "처음 받은 3일 치", 70, collected_hours_ago=12)
    _add_news(session, samsung, "새 기사", 1)
    _add_news(session, samsung, "경계에 수집", 30, collected_hours_ago=24)
    _add_news(session, samsung, "이미 본 기사", 30, collected_hours_ago=25)
    writer = FakeWriter({"stocks": [_item("005930")]})

    briefing.summarize_news(context, Market.KR, NOW, writer)

    # 고르는 순서는 게시 시각 최신순이다
    assert writer.prompt.splitlines()[1:] == ["1. 새 기사", "2. 늦게 수집", "3. 처음 받은 3일 치"]


def test_summarize_news_without_success_looks_back_by_collected_at(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "오래됐지만 방금 수집", 60, collected_hours_ago=1)
    _add_news(session, samsung, "오래전에 수집", 60, collected_hours_ago=25)
    writer = FakeWriter({"stocks": [_item("005930")]})

    briefing.summarize_news(context, Market.KR, NOW, writer)

    assert writer.prompt.splitlines()[1:] == ["1. 오래됐지만 방금 수집"]


@pytest.mark.parametrize("value", [0, -1, True, 2.5, "5", None])
def test_summarize_news_wrong_news_per_symbol_raises(
    context: JobContext, session: Session, samsung: Symbol, value: Any
) -> None:
    settings.put(session, "briefing.news_per_symbol", value)
    session.commit()
    _add_news(session, samsung, "기사")
    writer = FakeWriter({"stocks": [_item("005930")]})

    with pytest.raises(ValueError, match=r"briefing\.news_per_symbol"):
        briefing.summarize_news(context, Market.KR, NOW, writer)
    assert writer.calls == []


# --- 부르지 않는 경우 ---


def test_summarize_news_without_news_does_not_call(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "오래된 기사", 30)
    writer = FakeWriter({"stocks": []})

    result = briefing.summarize_news(context, Market.KR, NOW, writer)

    assert writer.calls == []
    assert (result.row_count, result.adapters, result.failed_targets) == (0, (), ())


def test_summarize_news_without_writer_skips(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "기사")

    result = briefing.summarize_news(context, Market.KR, NOW, None)

    assert (result.row_count, result.adapters, result.failed_targets) == (0, (), ())
    assert _summaries(session) == {}


# --- 검증 ---


def test_summarize_news_drops_only_invalid_items(context: JobContext, session: Session) -> None:
    codes = ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "META"]
    for code in codes:
        _add_news(session, _add_symbol(session, Market.US, code, code), f"{code} news")
    writer = FakeWriter(
        {
            "stocks": [
                _item("AAPL", "가" * 120, "positive"),  # 120자는 받는다
                _item("GOOG"),  # 보내지 않은 코드
                _item("AAPL", "두 번째 요약"),  # 두 번째로 나온 코드
                _item("MSFT", sentiment="bullish"),
                _item("NVDA", "   "),
                _item("TSLA", "가" * 121),
                {"summary": "코드가 없다", "sentiment": "neutral"},
                "글자",
                _item("AMZN", "  앞뒤 공백은 뗀다.  ", "negative"),
            ]
        }
    )

    result = briefing.summarize_news(context, Market.US, NOW, writer)

    date = dt.date(2026, 12, 30)
    assert _summaries(session) == {
        ("AAPL", date): ("가" * 120, "positive", MODEL),
        ("AMZN", date): ("앞뒤 공백은 뗀다.", "negative", MODEL),
    }
    assert result.row_count == 2
    assert result.notes == (
        "AI 요약 버림: GOOG(보내지 않은 코드), AAPL(같은 코드 중복), "
        "MSFT(정해지지 않은 sentiment), NVDA(빈 요약), TSLA(120자 초과), "
        "?(코드 없음), ?(코드 없음)",
    )
    # 항목만 버린 것은 실패가 아니다
    assert (result.failed_targets, result.error_kind, result.raw_response) == ((), None, None)


def test_summarize_news_duplicate_after_dropped_first_is_dropped(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "기사")
    writer = FakeWriter({"stocks": [_item("005930", ""), _item("005930")]})

    result = briefing.summarize_news(context, Market.KR, NOW, writer)

    assert _summaries(session) == {}
    assert result.row_count == 0
    assert result.notes == ("AI 요약 버림: 005930(빈 요약), 005930(같은 코드 중복)",)


@pytest.mark.parametrize(
    "reply",
    [{"stocks": {"code": "005930"}}, {"stocks": None}, {"briefing": "문장"}, [], "JSON이 아닌 글"],
)
def test_summarize_news_without_stocks_list_discards_all(
    context: JobContext, session: Session, samsung: Symbol, reply: Any
) -> None:
    _add_news(session, samsung, "기사")
    writer = FakeWriter(reply)

    result = briefing.summarize_news(context, Market.KR, NOW, writer)

    assert _summaries(session) == {}
    assert result.row_count == 0
    assert result.failed_targets == ("gemini",)
    assert result.adapters == ("gemini",)
    assert result.error_kind == ErrorKind.FORMAT_CHANGED
    assert result.raw_response == writer.reply
    assert result.format_changes == (FormatChange("gemini", "받은 글에 stocks 목록이 없습니다"),)
    assert result.notes == ("AI 요약 실패: 받은 글에 stocks 목록이 없습니다",)


def test_summarize_news_without_stocks_list_cuts_raw_response(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "기사")

    result = briefing.summarize_news(context, Market.KR, NOW, FakeWriter({"briefing": "가" * 5000}))

    # 다른 경로의 원본 응답처럼 2,000자에서 자른다. 받은 글은 이력의 문구에 싣지 않는다
    assert result.raw_response == ('{"briefing": "' + "가" * 5000)[:2000]
    assert "가" not in "".join(result.notes)


def test_summarize_news_empty_stocks_saves_nothing(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "기사")

    result = briefing.summarize_news(context, Market.KR, NOW, FakeWriter({"stocks": []}))

    assert _summaries(session) == {}
    assert (result.row_count, result.failed_targets, result.notes) == (0, (), ())


# --- 저장 ---


def test_summarize_news_same_day_overwrites(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    hynix = _add_symbol(session, Market.KR, "000660", "SK하이닉스")
    _add_news(session, samsung, "기사")
    _add_news(session, hynix, "기사")
    first = FakeWriter({"stocks": [_item("005930", "처음"), _item("000660", "그대로")]})
    second = FakeWriter({"stocks": [_item("005930", "다시", "positive")]})
    second.model = "gemini-next"

    briefing.summarize_news(context, Market.KR, NOW, first)
    result = briefing.summarize_news(context, Market.KR, NOW + dt.timedelta(hours=1), second)

    date = dt.date(2026, 12, 30)
    assert result.row_count == 1
    assert _summaries(session) == {
        ("005930", date): ("다시", "positive", "gemini-next"),
        ("000660", date): ("그대로", "neutral", MODEL),
    }


def test_summarize_news_next_day_adds_row(
    context: JobContext, session: Session, samsung: Symbol
) -> None:
    _add_news(session, samsung, "기사")
    writer = FakeWriter({"stocks": [_item("005930")]})

    briefing.summarize_news(context, Market.KR, NOW, writer)
    # 한국시간 12-31 00:00. UTC로는 아직 12월 30일이다
    briefing.summarize_news(context, Market.KR, NOW + dt.timedelta(hours=5), writer)

    assert {date for _, date in _summaries(session)} == {
        dt.date(2026, 12, 30),
        dt.date(2026, 12, 31),
    }


def test_summarize_news_us_morning_uses_new_york_date(
    context: JobContext, session: Session
) -> None:
    _add_news(session, _add_symbol(session, Market.US, "AAPL", "Apple"), "Apple news")
    now = dt.datetime(2026, 12, 29, 23, 0, tzinfo=dt.UTC)  # 한국 12-30 08:00, 뉴욕 12-29 18:00
    writer = FakeWriter({"stocks": [_item("AAPL", "애플 소식이다.", Sentiment.POSITIVE)]})

    briefing.summarize_news(context, Market.US, now, writer)

    assert writer.prompt == "## Apple (AAPL)\n1. Apple news"
    assert _summaries(session) == {
        ("AAPL", dt.date(2026, 12, 29)): ("애플 소식이다.", "positive", MODEL)
    }


# --- 어댑터 오류 ---


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (TemporaryError("gemini", "write", "HTTP 429 quota"), ErrorKind.TEMPORARY),
        (AuthError("gemini", "write", "HTTP 401"), ErrorKind.AUTH),
        (NotSupportedError("gemini", "write", "HTTP 400 safety", "원본"), ErrorKind.NOT_SUPPORTED),
        (FormatChangedError("gemini", "write", "모양이 다름", "원본"), ErrorKind.FORMAT_CHANGED),
    ],
)
def test_summarize_news_adapter_error_is_failed_target(
    context: JobContext, session: Session, samsung: Symbol, error: AdapterError, kind: ErrorKind
) -> None:
    _add_news(session, samsung, "기사")

    result = briefing.summarize_news(context, Market.KR, NOW, FakeWriter(error=error))

    assert _summaries(session) == {}
    assert result.row_count == 0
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


# --- 지시문과 로그 ---


def test_summarize_news_reads_prompt_file_every_run(
    context: JobContext,
    session: Session,
    samsung: Symbol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "briefing.md"
    monkeypatch.setattr(briefing, "PROMPT_PATH", path)
    _add_news(session, samsung, "기사")
    writer = FakeWriter({"stocks": [_item("005930")]})

    path.write_text("첫 지시문", encoding="utf-8")
    briefing.summarize_news(context, Market.KR, NOW, writer)
    path.write_text("고친 지시문", encoding="utf-8")
    briefing.summarize_news(context, Market.KR, NOW, writer)

    assert [system for _, system, _ in writer.calls] == ["첫 지시문", "고친 지시문"]


@pytest.mark.parametrize("text", ["", " \n\t\n"])
def test_summarize_news_empty_prompt_file_fails_without_calling(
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
    writer = FakeWriter({"stocks": [_item("005930")]})

    with pytest.raises(ValueError, match="지시문 파일이 비어 있습니다"):
        briefing.summarize_news(context, Market.KR, NOW, writer)
    assert writer.calls == [] and _summaries(session) == {}


def test_prompt_file_asks_only_stock_summaries() -> None:
    text = briefing.PROMPT_PATH.read_text(encoding="utf-8")

    assert briefing.PROMPT_PATH.name == "briefing.md"
    assert briefing.PROMPT_PATH.parent.name == "prompts"
    for word in ("stocks", "code", "summary", "sentiment", "positive", "negative", "neutral"):
        assert word in text
    assert "120자" in text
    assert "briefing" not in text  # M6은 브리핑 문장을 요청하지 않는다


def test_summarize_news_does_not_log_sent_or_received_text(
    context: JobContext, session: Session, samsung: Symbol, caplog: pytest.LogCaptureFixture
) -> None:
    _add_news(session, samsung, "비밀스러운 제목", snippet="비밀스러운 요약문")
    caplog.set_level(logging.DEBUG)

    briefing.summarize_news(
        context, Market.KR, NOW, FakeWriter({"stocks": [_item("005930", "받은 요약")]})
    )
    briefing.summarize_news(context, Market.KR, NOW, FakeWriter("받은 글이지만 JSON이 아니다"))
    briefing.summarize_news(
        context, Market.KR, NOW, FakeWriter(error=TemporaryError("gemini", "write", "HTTP 503"))
    )

    for word in ("비밀스러운", "받은 요약", "받은 글이지만"):
        assert word not in caplog.text
    assert "HTTP 503" in caplog.text
