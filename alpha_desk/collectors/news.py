"""뉴스 수집. DB 명세(DG02) 3.3절·5절과 어댑터 명세(DG01) 3절·5절을 따른다."""

import datetime as dt
import logging
import re
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from alpha_desk import domain, models, routing, settings
from alpha_desk.collectors import (
    JobContext,
    JobResult,
    blocked_result,
    blocks_adapter,
    fetch_first,
    format_changes_from,
    merge_results,
    watch_stock_ids,
)
from alpha_desk.domain import AdapterError, DataKind, FormatChangedError, Market, SymbolKind
from alpha_desk.ports import Adapter, NewsSource

logger = logging.getLogger(__name__)

LOOKBACK = dt.timedelta(days=3)  # 마지막 저장 기사가 이보다 오래됐거나 없으면 여기부터 받는다
SNIPPET_LIMIT = 1000  # 저장하는 요약문의 글자 수
MIN_CODE_LENGTH = 2  # 한 글자 코드(`F`, `T`)는 제목 판정에 쓰지 않는다
URL_CHUNK = 500  # 이미 저장된 주소를 한 번에 찾는 개수. SQLite의 변수 수 제한 안쪽이다
MORE_NOTE = "뉴스 더 있을 수 있음: "  # 수집 이력에 남기는 문구. 뒤에 대상(`KR:005930`)이 붙는다

# 미국 종목 이름의 뒤에서 떼는 꼬리. 낱말 꼬리는 앞에 공백이 있을 때만 뗀다(`Costco`의 `Co` 제외)
_NAME_TAIL = re.compile(
    r"(?:\s+(?:Inc|Corp|Corporation|Co|Company|Ltd|Limited|PLC|Holdings|Group|Class [A-C]|and)"
    r"|\.com|[\s,.&]+)$",
    re.IGNORECASE,
)
_NAME_HEAD = re.compile(r"^The\s+", re.IGNORECASE)  # 미국 종목 이름의 앞머리(`The Coca-Cola`)
_HANGUL = re.compile(r"[ㄱ-ㆎ가-힣]")


def collect(context: JobContext, now: dt.datetime) -> JobResult:
    """두 시장의 켜져 있는 관심종목(주식)의 뉴스를 받아 제목에 종목이 있는 새 기사만 저장한다.

    종목 하나 단위로 커밋한다. 한 종목이 실패해도 나머지는 계속한다. 다만 인증 오류나 호출 한도
    초과면 그 시장의 남은 종목은 부르지 않고 실패 대상으로만 남긴다. 건수는 새로 넣은 것만 센다.
    """
    with context.session_factory() as session:
        aliases = _aliases(session)
        targets = [
            (
                market,
                routing.route(session, DataKind.NEWS, market, SymbolKind.STOCK),
                watch_stock_ids(session, market),
            )
            for market in Market
        ]
    now = now.astimezone(dt.UTC)
    results = []
    for market, adapters, symbol_ids in targets:
        if not adapters:
            # 키가 없는 어댑터는 미설정으로 두고 건너뛴다(코딩 규칙 5절). 실패로 치지 않는다
            logger.info("뉴스 %s 건너뜀: 설정된 어댑터가 없습니다", market)
            continue
        for index, symbol_id in enumerate(symbol_ids):
            with context.session_factory() as session:
                result, blocked = _collect_symbol(session, symbol_id, adapters, now, aliases)
                results.append(result)
                if blocked:
                    logger.warning("뉴스 %s: 인증 오류나 한도 초과로 남은 종목을 건너뜀", market)
                    results.append(blocked_result(session, symbol_ids[index + 1 :]))
                    break
    return merge_results(*results)


def _aliases(session: Session) -> dict[str, list[str]]:
    """설정 `news.aliases`를 읽어 모양을 확인하고 돌려준다.

    값은 `{시장:코드: [별칭, ...]}`다. 모양이 다르면 `ValueError`로 그 실행을 끝낸다. 그대로 쓰면
    문자열 값은 글자 하나하나가 별칭이 되어 무관한 기사가 저장된다.
    """
    value: Any = settings.get(session, "news.aliases")
    if not isinstance(value, dict):
        raise ValueError(f"설정 news.aliases는 시장:코드별 목록이어야 합니다: {value!r}")
    for key, words in value.items():
        if not isinstance(words, list):
            raise ValueError(f"설정 news.aliases의 {key} 값은 목록이어야 합니다: {words!r}")
        for word in words:
            if not isinstance(word, str) or not word.strip():
                raise ValueError(
                    f"설정 news.aliases의 {key} 목록에는 빈 값이 아닌 문자열만 둘 수 있습니다:"
                    f" {word!r}"
                )
    return value


def _collect_symbol(
    session: Session,
    symbol_id: int,
    adapters: list[Adapter],
    now: dt.datetime,
    aliases: dict[str, list[str]],
) -> tuple[JobResult, bool]:
    """종목 하나를 받아 저장하고 커밋한다. 실패하면 되돌리고 실패 대상으로 돌려준다.

    둘째 값은 그 실패가 같은 어댑터를 더 불러도 소용없는 것(`blocks_adapter`)인지다.
    """
    symbol = session.get_one(models.Symbol, symbol_id)
    target = f"{symbol.market}:{symbol.code}"
    last_published_at = session.scalar(
        select(func.max(models.News.published_at)).where(models.News.symbol_id == symbol.id)
    )
    floor = now - LOOKBACK
    since = floor if last_published_at is None else max(last_published_at, floor)
    used: list[str] = []
    try:
        adapter, items, skipped = fetch_first(
            "뉴스",
            symbol,
            adapters,
            used,
            # 뉴스 연결 설정에 적힌 어댑터는 뉴스 기능을 구현한다
            lambda adapter: cast(NewsSource, adapter).news(_query(session, symbol, adapter), since),
        )
    except AdapterError as exc:
        session.rollback()
        logger.warning("뉴스 %s 실패: %s", target, exc)
        result = JobResult(
            failed_targets=(target,),
            adapters=tuple(used),
            error_kind=exc.kind,
            raw_response=exc.raw_response if isinstance(exc, FormatChangedError) else None,
            format_changes=format_changes_from(exc),
        )
        return result, blocks_adapter(exc)
    patterns = title_patterns(symbol, aliases.get(target, []))
    kept = [item for item in items if any(pattern.search(item.title) for pattern in patterns)]
    row_count = _store(session, symbol.id, kept, now)
    session.commit()
    result = JobResult(
        row_count=row_count,
        adapters=tuple(used),
        error_kind=None if skipped is None else skipped.kind,
        raw_response=None if skipped is None else skipped.raw_response,
        format_changes=format_changes_from(skipped),
        # 쪽 수 상한에서 멈춘 어댑터(`naver`)가 남기는 표시다. 인터페이스에는 없어 있을 때만 본다
        notes=(MORE_NOTE + target,) if getattr(adapter, "truncated", False) else (),
    )
    return result, False


def _query(session: Session, symbol: models.Symbol, adapter: Adapter) -> str:
    """검색어. 국내는 종목 이름, 미국은 `symbol_code`의 그 어댑터 코드(없으면 공통 코드)다."""
    if symbol.market == Market.KR:
        return symbol.name
    provider_code = session.get(models.SymbolCode, (symbol.id, adapter.name))
    return symbol.code if provider_code is None else provider_code.code


def title_patterns(symbol: models.Symbol, aliases: list[str]) -> list[re.Pattern[str]]:
    """제목 판정에 쓰는 낱말들. 이 가운데 하나가 제목에 있는 기사만 저장한다.

    이름과 별칭은 대소문자를 가리지 않는다. 미국 종목은 이름의 꼬리를 떼고, 두 글자 이상인 코드를
    대문자 그대로 더한다. 국내 종목은 코드를 쓰지 않는다.
    """
    is_us = symbol.market == Market.US
    words = [_strip_tails(symbol.name) if is_us else symbol.name, *aliases]
    patterns = [_pattern(word.strip(), re.IGNORECASE) for word in words if word.strip()]
    if is_us and len(symbol.code) >= MIN_CODE_LENGTH:
        patterns.append(_pattern(symbol.code, 0))
    return patterns


def _strip_tails(name: str) -> str:
    """미국 종목 이름에서 `Inc`·`Corp` 같은 꼬리를 되풀이해 떼고 앞머리 `The`를 뗀다.

    남는 것이 없으면 거기서 멈춘다(`Eli Lilly and Company` → `Eli Lilly`).
    """
    while True:
        stripped = _NAME_TAIL.sub("", name)
        if stripped == name or not stripped:
            return _NAME_HEAD.sub("", name) or name
        name = stripped


def _pattern(word: str, flags: int) -> re.Pattern[str]:
    """낱말 하나를 찾는 정규식. 한글이 든 낱말은 들어 있기만 하면 맞는다.

    그 밖의 낱말은 앞뒤가 영문·숫자가 아닐 때만 맞는다(`Apple`은 `Applebee`에 걸리지 않는다).
    `&`로 영문·숫자와 이어진 것도 다른 이름으로 본다(`KT`와 `G`는 `KT&G`에 걸리지 않는다).
    한글이 뒤따르는 것(`KT가`)은 조사일 수 있어 맞는 것으로 둔다.
    """
    if _HANGUL.search(word):
        return re.compile(re.escape(word), flags)
    return re.compile(
        rf"(?<![A-Za-z0-9])(?<![A-Za-z0-9]&){re.escape(word)}(?![A-Za-z0-9])(?!&[A-Za-z0-9])",
        flags,
    )


def _store(session: Session, symbol_id: int, items: list[domain.NewsItem], now: dt.datetime) -> int:
    """그 종목에 `url`이 아직 없는 기사만 넣고 넣은 건수를 돌려준다. 수집 시각은 `now`다.

    커밋하지 않는다. 다른 종목에 저장된 같은 기사는 이 종목에도 넣는다.
    """
    urls = list(dict.fromkeys(item.url for item in items))
    # 마지막 게시 시각부터 다시 받으므로 이미 저장한 기사가 겹쳐 온다
    stored: set[str] = set()
    for start in range(0, len(urls), URL_CHUNK):
        stored.update(
            session.scalars(
                select(models.News.url).where(
                    models.News.symbol_id == symbol_id,
                    models.News.url.in_(urls[start : start + URL_CHUNK]),
                )
            )
        )
    row_count = 0
    for item in items:
        if item.url in stored:
            continue
        stored.add(item.url)  # 받은 목록 안에서 같은 주소가 또 나와도 한 번만 넣는다
        session.add(
            models.News(
                symbol_id=symbol_id,
                url=item.url,
                title=item.title,
                publisher=item.publisher,
                published_at=item.published_at,
                snippet=item.snippet[:SNIPPET_LIMIT],
                collected_at=now,
            )
        )
        row_count += 1
    return row_count
