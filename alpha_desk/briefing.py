"""증시 브리핑 작성. 메시지 명세(DG05) 2절·4절, 전체 구조 명세(DG03) 5.2절을 따른다.

수치만으로 본문을 만들고, AI에 브리핑 문장과 종목별 뉴스 요약을 한 번에 받아 저장한 뒤 보낼
메시지를 돌려준다. 발송은 `alerts.send_briefing`이 한다. 보낸 글과 받은 글은 로그에 남기지 않는다.
"""

import datetime as dt
import json
import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from alpha_desk import leading, messages, queries, settings
from alpha_desk.adapters.http import sanitize
from alpha_desk.collectors import (
    KST,
    MARKET_CLOSE_HOUR,
    MARKET_ZONES,
    FormatChange,
    JobContext,
    JobResult,
    expected_day,
    format_changes_from,
    merge_results,
    watch_stock_ids,
)
from alpha_desk.domain import (
    AdapterError,
    ErrorKind,
    FormatChangedError,
    Market,
    Message,
    Sentiment,
    SymbolKind,
)
from alpha_desk.models import CollectRun, MarketBriefing, News, NewsSummary, PriceDaily, Symbol
from alpha_desk.ports import TextWriter

logger = logging.getLogger(__name__)

# 지시문. 코드를 고치지 않고 바꿀 수 있게 파일로 두고 실행할 때마다 읽는다
PROMPT_PATH = Path(__file__).parent / "prompts" / "briefing.md"
AI_ADAPTER = "gemini"  # 실패 대상과 쓴 어댑터로 적는 이름
# 메시지 구분. 발송 기록의 키 끝에 붙는다(`KR:2026-12-30:market`)
MARKET_PART, WATCH_PART = "market", "watch"
FIRST_RUN_WINDOW = dt.timedelta(hours=24)  # AI 문장이 있는 앞선 브리핑이 없을 때 뉴스를 보는 기간
LIMIT_KEY = "briefing.news_per_symbol"  # 종목마다 AI에 보내는 뉴스의 최대 건수
SNIPPET_LIMIT = 300  # AI에 보내는 요약문의 최대 글자 수
BRIEFING_LIMIT = 600  # 받은 브리핑 문장의 최대 글자 수. 스키마로 강제되지 않아 받은 뒤에 본다
SUMMARY_LIMIT = 120  # 받은 요약의 최대 글자 수
CODE_SHOWN = 20  # 버린 사유에 적는 코드의 최대 글자 수(AI가 준 글자다)
NO_NEWS_TEXT = "없음"  # 종목 뉴스가 없을 때 `# 종목 뉴스` 아래에 적는 글
DROP_PREFIX = "AI 요약 버림: "
FAILURE_PREFIX = "AI 요약 실패: "  # 수집 이력에 남기는 실패 원인. 받은 글·보낸 글은 싣지 않는다
SKIP_PREFIX = "브리핑 안 함: "
# 일부 수집 실패 줄에 적는 구역의 순서
FAILED_ZONE_ORDER = (
    messages.FAILED_INDEX,
    messages.FAILED_FLOW,
    messages.FAILED_THEME,
    messages.FAILED_SECTOR,
    messages.FAILED_LEADING,
)

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "briefing": {"type": "string"},
        "stocks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "code": {"type": "string"},
                    "summary": {"type": "string"},
                    "sentiment": {"type": "string", "enum": [str(value) for value in Sentiment]},
                },
                "required": ["code", "summary", "sentiment"],
            },
        },
    },
    "required": ["briefing", "stocks"],
}


@dataclass(frozen=True)
class Briefing:
    """`make`의 결과. 브리핑을 만들지 않았으면(휴장, 수집·지수 실패) 날짜와 메시지가 없다."""

    result: JobResult
    day: dt.date | None = None  # 브리핑 날짜
    # 메시지 구분(`market`, `watch`)별 보낼 메시지. 관심종목 요약은 없을 수 있다
    messages: Mapping[str, Message] = field(default_factory=dict)


@dataclass(frozen=True)
class _Material:
    """AI에 보낼 종목 하나의 자료. 뉴스는 (제목, 요약문)이고 최신순이다."""

    symbol_id: int
    code: str
    name: str
    news: tuple[tuple[str, str], ...]


def make(
    context: JobContext,
    market: Market,
    now: dt.datetime,
    writer: TextWriter | None,
    collect: Callable[[], bool | None],
) -> Briefing:
    """그 시장의 브리핑 하나를 만들어 저장하고, 결과와 보낼 메시지를 돌려준다.

    `collect`는 그 시장의 수집을 한 번 실행하거나(참) 돌고 있는 실행이 끝나기를 기다리는(거짓)
    함수다. 기다리다 그만두면 `None`을 돌려준다. `writer`가 없으면(`gemini`가 등록되지 않았거나
    미설정) AI를 부르지 않는다(성공). 그 날짜의 AI 문장이 이미 저장돼 있어도 부르지 않고 저장된
    문장과 요약을 그대로 쓴다(성공). 다시 받으면 이미 보낸 메시지와 달라지기 때문이다.
    AI가 실패해도(지시문 파일이나 설정값이 잘못된 것도 같다) 수치만으로 저장하고 메시지를
    돌려주며, 결과에는 실패 대상 `gemini`를 남긴다. 수집의 일부 실패는 본문에 밝힐 뿐 실패로
    만들지 않는다. 건수는 브리핑 1과 저장한 요약 수의 합이다.
    """
    expected = expected_day(market, now)
    run = _collect_run(context, market, expected, collect)
    if run is None:
        logger.warning("브리핑 %s: 기대 거래일 %s의 끝난 수집 이력이 없습니다", market, expected)
        return Briefing(JobResult(failed_targets=(f"{market}:collect",)))
    failed = queries.failed_targets(run)
    today = now.astimezone(KST).date()  # 이벤트의 "오늘"은 보내는 날의 한국 날짜다
    with context.session_factory() as session:
        benchmark = settings.get(session, "leading.benchmark").get(market)
        target = f"{market}:{benchmark}"
        # 장중에 손으로 실행하면 오늘의 봉이 이미 있다. 끝난 거래일까지의 봉만 본다
        last = _last_bar_date(session, market, benchmark, expected)
        if target in failed or last is None:
            logger.warning("브리핑 %s: 기준 지수 %s의 일봉을 받지 못했습니다", market, benchmark)
            return Briefing(JobResult(failed_targets=(target,)))
        if last != expected:
            note = f"{SKIP_PREFIX}{market} (지수 일봉 {last:%y/%m/%d}, 기대 {expected:%y/%m/%d})"
            logger.info(note)
            return Briefing(JobResult(notes=(note,)))
        day = expected
        zones, quote_failed = _failed_zones(session, market, failed)
        base = _market_message(session, market, day, today, zones)
        stored = queries.market_briefing(session, market, day)
        has_ai_text = stored is not None and stored.ai_text is not None
        ai_input: tuple[str, list[_Material]] | None = None
        ai_result = JobResult()
        if writer is not None and not has_ai_text:
            since = queries.last_ai_briefing_at(session, market, day) or now - FIRST_RUN_WINDOW
            try:
                ai_input = _system_prompt(), _materials(session, market, since, now)
            except ValueError as exc:
                # 부를 수 없는 것도 AI 실패다. 수치만으로 저장하고 보낸다
                logger.warning("브리핑 %s: AI 문장 실패: %s", market, exc)
                ai_result = JobResult(
                    failed_targets=(AI_ADAPTER,), notes=(FAILURE_PREFIX + str(exc),)
                )
    body = messages.plain_text(base)
    # 호출이 길어(180초까지) 부르는 동안에는 세션을 열어 두지 않는다
    ai_text = None
    rows: list[dict[str, Any]] = []
    if writer is None:
        # 키가 없는 어댑터는 미설정으로 두고 건너뛴다(코딩 규칙 5절). 실패로 치지 않는다
        logger.info("브리핑 %s: 설정된 AI 어댑터가 없어 수치만으로 만듭니다", market)
    elif has_ai_text:
        logger.info("브리핑 %s: 그 날짜의 AI 문장이 이미 있어 다시 받지 않습니다", market)
    elif ai_input is not None:
        system, materials = ai_input
        ai_text, summaries, ai_result = _write(writer, market, system, body, materials)
        rows = [
            {
                "symbol_id": material.symbol_id,
                "date": day,
                "summary": summaries[material.code][0],
                "sentiment": summaries[material.code][1],
                "model": writer.model,
            }
            for material in materials
            if material.code in summaries
        ]
    with context.session_factory() as session:
        stored_text = _store(session, market, day, body, ai_text, rows, now)
        # 이번에 AI를 부르지 않았어도 같은 날 앞서 받은 문장과 요약이 있으면 싣는다
        out = {MARKET_PART: messages.with_ai_summary(base, stored_text)}
        watch = _watch_message(session, market, day, today, quote_failed)
        if watch is not None:
            out[WATCH_PART] = watch
    return Briefing(merge_results(JobResult(row_count=1 + len(rows)), ai_result), day, out)


# --- 수집 확인과 날짜 ---


def _collect_run(
    context: JobContext, market: Market, expected: dt.date, collect: Callable[[], bool | None]
) -> CollectRun | None:
    """기대 거래일의 장 마감(현지 16:00) 뒤에 시작해 끝난 수집 이력. 끝내 없으면 `None`이다.

    없으면 `collect`를 부른다. 돌고 있던 실행을 기다렸는데 그 실행이 조건에 맞지 않으면(장 마감
    전에 시작했거나 오류로 끝남) 한 번 더 불러 실행한다. 실행은 한 번을 넘지 않고, 기다리다
    그만뒀으면(`None`) 다시 부르지 않는다.
    """
    closed_at = dt.datetime.combine(expected, dt.time(MARKET_CLOSE_HOUR), MARKET_ZONES[market])
    job = queries.COLLECT_JOBS[market]

    def find() -> CollectRun | None:
        with context.session_factory() as session:
            return queries.finished_run_since(session, job, closed_at.astimezone(dt.UTC))

    run = find()
    if run is None:
        ran = collect()
        run = find()
        if run is None and ran is False:
            collect()
            run = find()
    return run


def _last_bar_date(
    session: Session, market: Market, code: str | None, until: dt.date
) -> dt.date | None:
    """그 시장 기준 지수의 `until`까지의 마지막 일봉 날짜. 지수나 그런 일봉이 없으면 `None`이다.

    `until`(기대 거래일)과 다르면 그날은 휴장이다. 뒤의 봉(휴장 다음 날의 장중)은 보지 않는다.
    """
    symbol = None if code is None else queries.find_symbol(session, market, code)
    if symbol is None:
        return None
    return session.scalar(
        select(func.max(PriceDaily.date)).where(
            PriceDaily.symbol_id == symbol.id, PriceDaily.date <= until
        )
    )


def _failed_zones(
    session: Session, market: Market, failed: Collection[str]
) -> tuple[list[str], bool]:
    """수집 이력의 실패 대상을 (시장 브리핑에 적을 구역 이름들, 등락이 실패했는지)로 바꾼다.

    기준 지수의 실패는 앞에서 걸렀다. 어느 것에도 들지 않는 `시장:코드`는 종목의 일봉이다.
    켜진 관심종목의 것이면 등락, 아니면(섹터 ETF, 주도주 후보) 테마(국장)·섹터(미장)다.
    섹터 수집을 통째로 하지 못했으면(`시장:sectors`) 판정도 하지 못한 것이다.
    """
    index_targets = {f"{market}:{symbol.code}" for symbol in queries.indices(session, market)}
    watch_targets = {f"{market}:{symbol.code}" for symbol in queries.watchlist(session, market)}
    sector_zone = messages.FAILED_THEME if market == Market.KR else messages.FAILED_SECTOR
    zones: set[str] = set()
    for target in failed:
        if target in index_targets:
            zones.add(messages.FAILED_INDEX)
        elif target.startswith(f"{market}:flow:"):
            zones.add(messages.FAILED_FLOW)
        elif target == f"{market}:sectors":
            zones.update((sector_zone, messages.FAILED_LEADING))
        elif target.startswith(f"{market}:theme"):
            zones.add(sector_zone)
        elif target == f"{market}:leading":
            zones.add(messages.FAILED_LEADING)
        elif target in watch_targets:
            zones.add(messages.FAILED_QUOTE)
        else:
            zones.add(sector_zone)
    return [zone for zone in FAILED_ZONE_ORDER if zone in zones], messages.FAILED_QUOTE in zones


# --- 수치 본문과 메시지 ---


def _quote_rows(
    session: Session, symbols: Sequence[Symbol], day: dt.date, *, is_index: bool
) -> list[messages.QuoteRow]:
    """지수·등락 표의 줄. 그 날짜의 일봉이 없는 종목은 종가를 비운다(앞선 봉의 값을 싣지 않는다)."""
    return [
        messages.QuoteRow(
            name=quote.symbol.name,
            close=quote.close if quote.date == day else None,
            change_pct=quote.change_pct,
            currency=None if is_index else quote.symbol.currency,
        )
        for quote in queries.quotes(session, symbols, day)
    ]


def _market_message(
    session: Session, market: Market, day: dt.date, today: dt.date, failed: Sequence[str]
) -> Message:
    """시장 브리핑의 수치 본문(AI 요약 구역 없음). 이벤트는 `today`부터 정해 둔 일수까지다."""
    sectors, exited = queries.leading_sectors(session, market, day)
    event_days = settings.get(session, "event.briefing_days")
    events = queries.key_events(session, today, today + dt.timedelta(days=event_days))
    return messages.market_briefing_message(
        market,
        day,
        indices=_quote_rows(session, queries.indices(session, market), day, is_index=True),
        flows=[
            messages.FlowRow(
                name=code,
                foreign_net=flow.foreign_net,
                institution_net=flow.institution_net,
                individual_net=flow.individual_net,
            )
            for code, flow in queries.market_flows(session, market, day).items()
        ],
        leading=[
            messages.LeadingRow(
                group_id=sector.group_id,
                name=sector.name,
                rank=sector.rank,
                status=sector.status,
                streak_days=sector.streak_days,
                returns=sector.returns,
            )
            for sector in sectors
        ],
        exited=exited,
        leading_stocks={
            group_id: [
                messages.LeadingStockRow(name=stock.name, return_pct=stock.return_pct)
                for stock in stocks
            ]
            for group_id, stocks in queries.leading_stocks(session, market, day).items()
        },
        strong=[
            messages.StrongRow(
                name=sector.name, change_pct=sector.change_pct, is_leading=sector.is_leading
            )
            for sector in leading.strong_sectors(session, market, day)
        ],
        macro=[
            messages.MacroRow(
                name=stat.series.name,
                unit=stat.series.unit,
                date=stat.date,
                value=stat.value,
                change=stat.change,
                in_points=stat.in_points,
            )
            for stat in queries.briefing_macro(session, market, day)
        ],
        events=[
            messages.EventRow(date=event.date, title=event.title, note=event.note)
            for event in events
        ],
        periods=settings.get(session, "leading.periods"),
        event_days=event_days,
        failed=failed,
        table_emoji=settings.get(session, "alert.table_emoji"),
    )


def _watch_message(
    session: Session, market: Market, day: dt.date, today: dt.date, quote_failed: bool
) -> Message | None:
    """관심종목 요약. 저장된 그 날짜의 뉴스 요약을 싣는다. 보낼 것이 없으면 `None`이다.

    등락은 관심종목 전체, 실적 발표(미장)·공시·뉴스 요약은 주식만 싣는다. 관심종목이 없거나,
    그 날짜의 일봉이 하나도 없는데 수집 실패도 아니면(등록 직후) 만들지 않는다.
    """
    watch = queries.watchlist(session, market)
    quotes = _quote_rows(session, watch, day, is_index=False)
    if not quote_failed and all(row.close is None for row in quotes):
        return None
    stocks = {symbol.id: symbol for symbol in watch if symbol.kind == SymbolKind.STOCK}
    event_days = settings.get(session, "event.briefing_days")
    earnings: list[messages.EventRow] = []
    if market == Market.US:
        until = today + dt.timedelta(days=event_days)
        upcoming = queries.next_earnings(session, list(stocks), today)
        earnings = [
            messages.EventRow(date=event.date, title=stocks[symbol_id].name, note=event.note)
            for symbol_id, event in sorted(
                upcoming.items(), key=lambda item: (item[1].date, stocks[item[0]].name)
            )
            if event.date <= until
        ]
    # 브리핑 날짜의 현지 0시부터 다음 날 현지 0시 전까지 접수된 공시다
    zone = MARKET_ZONES[market]
    start = dt.datetime.combine(day, dt.time.min, zone)
    end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time.min, zone)
    summaries = queries.news_summaries(session, list(stocks), day)
    return messages.watch_summary_message(
        market,
        day,
        quotes=quotes,
        earnings=earnings,
        disclosures=[
            messages.DisclosureAlert(
                name=symbol.name,
                code=symbol.code,
                title=disclosure.title,
                form_type=disclosure.form_type,
                filed_at=disclosure.filed_at,
                url=disclosure.url,
            )
            for disclosure, symbol in queries.disclosures_between(session, market, start, end)
        ],
        news=[
            messages.NewsLine(
                name=symbol.name,
                summary=summaries[symbol_id].summary,
                sentiment=summaries[symbol_id].sentiment,
            )
            for symbol_id, symbol in stocks.items()
            if symbol_id in summaries
        ],
        event_days=event_days,
        failed=[messages.FAILED_QUOTE] if quote_failed else [],
        table_emoji=settings.get(session, "alert.table_emoji"),
    )


def _store(
    session: Session,
    market: Market,
    day: dt.date,
    body: str,
    ai_text: str | None,
    summaries: list[dict[str, Any]],
    now: dt.datetime,
) -> str | None:
    """브리핑과 종목 요약을 저장하고, 저장된 AI 문장을 돌려준다. 같은 날 다시 만들면 덮어쓴다.

    `ai_text`와 `created_at`은 처음 만들 때와 새 AI 문장을 받았을 때만 적는다. `created_at`이
    다음 브리핑이 볼 뉴스의 기준 시각이기 때문이다. 요약(`news_summary`의 줄)의 날짜는 브리핑
    날짜다.
    """
    stored = queries.market_briefing(session, market, day)
    if stored is None:
        stored = MarketBriefing(market=market, date=day, body=body, ai_text=ai_text, created_at=now)
        session.add(stored)
    else:
        stored.body = body
        if ai_text is not None:
            stored.ai_text, stored.created_at = ai_text, now
    if summaries:
        statement = insert(NewsSummary)
        session.execute(
            statement.on_conflict_do_update(
                index_elements=[NewsSummary.symbol_id, NewsSummary.date],
                set_={
                    "summary": statement.excluded.summary,
                    "sentiment": statement.excluded.sentiment,
                    "model": statement.excluded.model,
                },
            ),
            summaries,
        )
    stored_text = stored.ai_text
    session.commit()
    return stored_text


# --- AI ---


def _system_prompt() -> str:
    """지시문 파일의 글. 비어 있으면 `ValueError`다."""
    system = PROMPT_PATH.read_text(encoding="utf-8")
    if not system.strip():
        # 지시문 없이 부르면 한도만 쓰고 쓸 수 없는 글을 받는다
        raise ValueError(f"지시문 파일이 비어 있습니다: prompts/{PROMPT_PATH.name}")
    return system


def _materials(
    session: Session, market: Market, since: dt.datetime, until: dt.datetime
) -> list[_Material]:
    """종목별로 `since` 뒤 `until`까지 수집된 뉴스를 게시 시각 최신순으로 모은다.

    뉴스가 없는 종목은 뺀다. 게시 시각이 아니라 수집 시각으로 가린다. 지난 브리핑 전에 게시됐어도
    그 뒤에 수집된 기사는 아직 요약에 들지 않았기 때문이다. `until`(작업 시작 시각)이 다음
    브리핑의 `since`가 되므로, 그 뒤(수집을 기다리는 동안)에 수집된 기사는 다음 브리핑이 본다.
    같은 제목은 한 번만(최신 것) 싣고, 종목마다 `briefing.news_per_symbol`건까지 싣는다.
    설정값이 1 이상의 정수가 아니면 `ValueError`다.
    """
    limit: Any = settings.get(session, LIMIT_KEY)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"설정 {LIMIT_KEY}는 1 이상의 정수여야 합니다: {limit!r}")
    materials = []
    for symbol_id in watch_stock_ids(session, market):
        rows = session.execute(
            select(News.title, News.snippet)
            .where(
                News.symbol_id == symbol_id,
                News.collected_at > since,
                News.collected_at <= until,
            )
            .order_by(News.published_at.desc(), News.id.desc())
        )
        news: dict[str, str] = {}
        for title, snippet in rows:
            # 같은 제목은 먼저 나온(최신) 것만 남긴다
            news.setdefault(_one_line(title), _one_line(snippet)[:SNIPPET_LIMIT])
        if not news:
            continue
        symbol = session.get_one(Symbol, symbol_id)
        materials.append(
            _Material(symbol_id, symbol.code, _one_line(symbol.name), tuple(news.items())[:limit])
        )
    return materials


def _one_line(text: str) -> str:
    """줄바꿈과 겹친 공백을 한 칸으로 줄인다. 자료(`## 종목`, 번호)와 메시지의 줄 구조를 지킨다."""
    return " ".join(text.split())


def _prompt(body: str, materials: list[_Material]) -> str:
    """AI에 보낼 글. 시장 브리핑의 수치 본문과, 종목 이름·코드, 뉴스 제목·요약문만 담는다."""
    lines = ["# 시장 브리핑", "", body, "", "# 종목 뉴스"]
    if not materials:
        # 종목 뉴스가 없어도 브리핑 문장 때문에 부른다
        lines += ["", NO_NEWS_TEXT]
    for material in materials:
        lines += ["", f"## {material.name} ({material.code})"]
        for number, (title, snippet) in enumerate(material.news, start=1):
            lines.append(f"{number}. {title}")
            if snippet:
                lines.append(f"   {snippet}")
    return "\n".join(lines)


def _write(
    writer: TextWriter, market: Market, system: str, body: str, materials: list[_Material]
) -> tuple[str | None, dict[str, tuple[str, Sentiment]], JobResult]:
    """AI를 한 번 불러 (브리핑 문장, 코드별 요약과 분위기, 결과)를 돌려준다. 다시 부르지 않는다.

    `system`은 지시문이다. 어댑터 오류(시간 초과 포함)이거나 받은 글 전체를 버리면 문장이 없고
    실패 대상 `gemini`다. `stocks`가 목록이 아니면 종목 요약만 버린다.
    """
    try:
        text = writer.write(_prompt(body, materials), system=system, schema=SCHEMA)
    except AdapterError as exc:
        # 오류 문구는 어댑터가 비밀값을 가려 만든 것이고 보낸 글은 들어 있지 않다
        logger.warning("브리핑 %s: AI 문장 실패: %s", market, exc)
        return (
            None,
            {},
            JobResult(
                failed_targets=(AI_ADAPTER,),
                adapters=(AI_ADAPTER,),
                error_kind=exc.kind,
                raw_response=exc.raw_response if isinstance(exc, FormatChangedError) else None,
                format_changes=format_changes_from(exc),
                notes=(FAILURE_PREFIX + exc.cause,),
            ),
        )
    try:
        briefing, stocks = _parse(text)
    except ValueError as exc:
        cause = str(exc)
        logger.warning("브리핑 %s: AI 문장 실패: %s", market, cause)
        return (
            None,
            {},
            JobResult(
                failed_targets=(AI_ADAPTER,),
                adapters=(AI_ADAPTER,),
                error_kind=ErrorKind.FORMAT_CHANGED,
                raw_response=sanitize(text),
                format_changes=(FormatChange(AI_ADAPTER, cause),),
                notes=(FAILURE_PREFIX + cause,),
            ),
        )
    if stocks is None:
        kept, dropped = {}, ["stocks가 목록이 아님"]
    else:
        kept, dropped = _validate(stocks, {material.code for material in materials})
    notes = (DROP_PREFIX + ", ".join(dropped),) if dropped else ()
    return briefing, kept, JobResult(adapters=(AI_ADAPTER,), notes=notes)


def _parse(text: str) -> tuple[str, list[Any] | None]:
    """받은 글에서 (브리핑 문장, `stocks` 목록)을 꺼낸다. `stocks`가 목록이 아니면 `None`이다.

    JSON 객체가 아니거나 `briefing`이 비었거나 `BRIEFING_LIMIT`자를 넘으면 받은 글 전체를 쓸 수
    없다. 그 원인을 담아 `ValueError`를 낸다(받은 글은 담지 않는다).
    """
    try:
        payload = json.loads(text)
    except ValueError:
        raise ValueError("받은 글이 JSON이 아닙니다") from None
    briefing = payload.get("briefing") if isinstance(payload, dict) else None
    if not isinstance(briefing, str) or not briefing.strip():
        raise ValueError("받은 글에 briefing 문장이 없습니다")
    briefing = briefing.strip()
    if len(briefing) > BRIEFING_LIMIT:
        raise ValueError(f"briefing이 {BRIEFING_LIMIT}자를 넘습니다({len(briefing)}자)")
    stocks = payload.get("stocks")
    return briefing, stocks if isinstance(stocks, list) else None


def _validate(
    stocks: list[Any], sent_codes: set[str]
) -> tuple[dict[str, tuple[str, Sentiment]], list[str]]:
    """항목을 검증해 (코드별 요약과 분위기, 버린 사유들)을 돌려준다. 어긋난 항목만 버린다.

    같은 코드는 처음 나온 항목만 본다. 처음 것이 버려졌어도 두 번째 것은 쓰지 않는다.
    """
    kept: dict[str, tuple[str, Sentiment]] = {}
    dropped: list[str] = []
    seen: set[str] = set()
    for item in stocks:
        code = item.get("code") if isinstance(item, dict) else None
        if not isinstance(code, str):
            dropped.append("?(코드 없음)")
            continue
        summary, sentiment = item.get("summary"), item.get("sentiment")
        if code not in sent_codes:
            reason = "보내지 않은 코드"
        elif code in seen:
            reason = "같은 코드 중복"
        elif sentiment not in tuple(Sentiment):
            reason = "정해지지 않은 sentiment"
        elif not isinstance(summary, str) or not summary.strip():
            reason = "빈 요약"
        elif len(summary.strip()) > SUMMARY_LIMIT:
            reason = f"{SUMMARY_LIMIT}자 초과"
        else:
            reason = None
        seen.add(code)
        if reason is None:
            # 요약은 메시지의 한 줄이다. 줄바꿈이 섞여 와도 한 줄로 접는다
            kept[code] = (_one_line(summary), Sentiment(sentiment))
        else:
            dropped.append(f"{_one_line(code)[:CODE_SHOWN]}({reason})")
    return kept, dropped
