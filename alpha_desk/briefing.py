"""AI 문장. 메시지 명세(DG05) 4절·5절, DB 명세(DG02) 3.3절을 따른다.

M6은 종목별 뉴스 요약만 만든다. 보낸 글과 받은 글은 로그에 남기지 않는다.
"""

import datetime as dt
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from alpha_desk import queries, settings
from alpha_desk.adapters.http import sanitize
from alpha_desk.collectors import (
    KST,
    FormatChange,
    JobContext,
    JobResult,
    format_changes_from,
    watch_stock_ids,
)
from alpha_desk.domain import AdapterError, ErrorKind, FormatChangedError, Market, Sentiment
from alpha_desk.models import News, NewsSummary, Symbol
from alpha_desk.ports import TextWriter

logger = logging.getLogger(__name__)

# 지시문. 코드를 고치지 않고 바꿀 수 있게 파일로 두고 실행할 때마다 읽는다
PROMPT_PATH = Path(__file__).parent / "prompts" / "briefing.md"
# 시장별 요약 작업의 이름. 작업 표(`scheduler.JOBS`)의 이름과 같다
BRIEFING_JOBS = {Market.KR: "briefing_kr", Market.US: "briefing_us"}
# `news_summary.date`를 정하는 시장의 현지 시간대
MARKET_ZONES = {Market.KR: KST, Market.US: ZoneInfo("America/New_York")}
AI_ADAPTER = "gemini"  # 실패 대상과 쓴 어댑터로 적는 이름
FIRST_RUN_WINDOW = dt.timedelta(hours=24)  # 성공한 실행이 없을 때 뉴스를 거슬러 보는 기간
LIMIT_KEY = "briefing.news_per_symbol"  # 종목마다 AI에 보내는 뉴스의 최대 건수
SNIPPET_LIMIT = 300  # AI에 보내는 요약문의 최대 글자 수
SUMMARY_LIMIT = 120  # 받은 요약의 최대 글자 수. 스키마로 강제되지 않아 받은 뒤에 본다
CODE_SHOWN = 20  # 버린 사유에 적는 코드의 최대 글자 수(AI가 준 글자다)
DROP_PREFIX = "AI 요약 버림: "
FAILURE_PREFIX = "AI 요약 실패: "  # 수집 이력에 남기는 실패 원인. 받은 글·보낸 글은 싣지 않는다

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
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
        }
    },
    "required": ["stocks"],
}


@dataclass(frozen=True)
class _Material:
    """AI에 보낼 종목 하나의 자료. 뉴스는 (제목, 요약문)이고 최신순이다."""

    symbol_id: int
    code: str
    name: str
    news: tuple[tuple[str, str], ...]


def summarize_news(
    context: JobContext, market: Market, now: dt.datetime, writer: TextWriter | None
) -> JobResult:
    """그 시장의 관심종목(주식) 뉴스를 AI로 요약해 `news_summary`에 저장한다.

    `writer`가 없으면(`gemini`가 등록되지 않았거나 미설정) 건너뛴다. 뉴스가 있는 종목이 없으면
    부르지 않는다. 시장마다 한 번에 모든 종목을 보낸다. 건수는 저장한 요약의 수다.
    """
    if writer is None:
        # 키가 없는 어댑터는 미설정으로 두고 건너뛴다(코딩 규칙 5절). 실패로 치지 않는다
        logger.info("뉴스 요약 %s 건너뜀: 설정된 AI 어댑터가 없습니다", market)
        return JobResult()
    # 호출이 길어(큰 모델은 95초) 부르는 동안에는 세션을 열어 두지 않는다
    with context.session_factory() as session:
        materials = _materials(session, market, now)
    if not materials:
        logger.info("뉴스 요약 %s 건너뜀: 새 뉴스가 없습니다", market)
        return JobResult()
    system = PROMPT_PATH.read_text(encoding="utf-8")
    if not system.strip():
        # 지시문 없이 부르면 한도만 쓰고 쓸 수 없는 글을 받는다
        raise ValueError(f"지시문 파일이 비어 있습니다: prompts/{PROMPT_PATH.name}")
    try:
        text = writer.write(_prompt(materials), system=system, schema=SCHEMA)
    except AdapterError as exc:
        # 오류 문구는 어댑터가 비밀값을 가려 만든 것이고 보낸 글은 들어 있지 않다
        logger.warning("뉴스 요약 %s 실패: %s", market, exc)
        return JobResult(
            failed_targets=(AI_ADAPTER,),
            adapters=(AI_ADAPTER,),
            error_kind=exc.kind,
            raw_response=exc.raw_response if isinstance(exc, FormatChangedError) else None,
            format_changes=format_changes_from(exc),
            notes=(FAILURE_PREFIX + exc.cause,),
        )
    stocks = _stocks(text)
    if stocks is None:
        cause = "받은 글에 stocks 목록이 없습니다"
        logger.warning("뉴스 요약 %s 실패: %s", market, cause)
        return JobResult(
            failed_targets=(AI_ADAPTER,),
            adapters=(AI_ADAPTER,),
            error_kind=ErrorKind.FORMAT_CHANGED,
            raw_response=sanitize(text),
            format_changes=(FormatChange(AI_ADAPTER, cause),),
            notes=(FAILURE_PREFIX + cause,),
        )
    kept, dropped = _validate(stocks, {material.code for material in materials})
    symbol_ids = {material.code: material.symbol_id for material in materials}
    date = now.astimezone(MARKET_ZONES[market]).date()
    rows = [
        {
            "symbol_id": symbol_ids[code],
            "date": date,
            "summary": summary,
            "sentiment": sentiment,
            "model": writer.model,
        }
        for code, (summary, sentiment) in kept.items()
    ]
    if rows:
        with context.session_factory() as session:
            statement = insert(NewsSummary)
            # 같은 날 다시 만들면 덮어쓴다
            session.execute(
                statement.on_conflict_do_update(
                    index_elements=[NewsSummary.symbol_id, NewsSummary.date],
                    set_={
                        "summary": statement.excluded.summary,
                        "sentiment": statement.excluded.sentiment,
                        "model": statement.excluded.model,
                    },
                ),
                rows,
            )
            session.commit()
    return JobResult(
        row_count=len(rows),
        adapters=(AI_ADAPTER,),
        notes=(DROP_PREFIX + ", ".join(dropped),) if dropped else (),
    )


def _materials(session: Session, market: Market, now: dt.datetime) -> list[_Material]:
    """종목별로 기준 시각 뒤에 수집된 뉴스를 게시 시각 최신순으로 모은다. 뉴스가 없는 종목은 뺀다.

    기준 시각은 그 시장 요약 작업의 마지막 성공 실행 시각이고, 없으면 24시간 전이다. 게시 시각이
    아니라 수집 시각으로 가린다. 지난 요약 전에 게시됐어도 그 뒤에 수집된 기사는 아직 요약에
    들지 않았기 때문이다.
    같은 제목은 한 번만(최신 것) 싣고, 종목마다 `briefing.news_per_symbol`건까지 싣는다.
    설정값이 1 이상의 정수가 아니면 `ValueError`로 그 실행을 끝낸다.
    """
    limit: Any = settings.get(session, LIMIT_KEY)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"설정 {LIMIT_KEY}는 1 이상의 정수여야 합니다: {limit!r}")
    since = queries.last_success_at(session, BRIEFING_JOBS[market]) or now - FIRST_RUN_WINDOW
    materials = []
    for symbol_id in watch_stock_ids(session, market):
        rows = session.execute(
            select(News.title, News.snippet)
            .where(News.symbol_id == symbol_id, News.collected_at > since)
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
    """줄바꿈과 겹친 공백을 한 칸으로 줄인다. 자료의 줄 구조(`## 종목`, 번호)를 지킨다."""
    return " ".join(text.split())


def _prompt(materials: list[_Material]) -> str:
    """AI에 보낼 글. 종목 이름과 코드, 뉴스 제목과 요약문만 담는다."""
    lines: list[str] = []
    for material in materials:
        if lines:
            lines.append("")
        lines.append(f"## {material.name} ({material.code})")
        for number, (title, snippet) in enumerate(material.news, start=1):
            lines.append(f"{number}. {title}")
            if snippet:
                lines.append(f"   {snippet}")
    return "\n".join(lines)


def _stocks(text: str) -> list[Any] | None:
    """받은 글에서 `stocks` 목록을 꺼낸다. JSON 객체가 아니거나 목록이 없으면 `None`이다."""
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    stocks = payload.get("stocks") if isinstance(payload, dict) else None
    return stocks if isinstance(stocks, list) else None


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
            kept[code] = (summary.strip(), Sentiment(sentiment))
        else:
            dropped.append(f"{_one_line(code)[:CODE_SHOWN]}({reason})")
    return kept, dropped
