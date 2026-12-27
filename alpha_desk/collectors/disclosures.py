"""공시 수집. DB 명세(DG02) 3.3절·4절·5절과 어댑터 명세(DG01) 3절·5절을 따른다."""

import datetime as dt
import logging
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from alpha_desk import domain, models, routing, settings
from alpha_desk.collectors import (
    KST,
    JobContext,
    JobResult,
    ensure_identifier,
    fetch_first,
    format_changes_from,
    merge_results,
    watch_stock_ids,
)
from alpha_desk.domain import AdapterError, DataKind, FormatChangedError, Market, SymbolKind
from alpha_desk.ports import Adapter, DisclosureSource

logger = logging.getLogger(__name__)

AMENDMENT_SUFFIX = "/A"  # 미국 정정본의 서식 뒤에 붙는다 (예: `8-K/A`)
ID_CHUNK = 500  # 이미 저장된 접수번호를 한 번에 찾는 개수. SQLite의 변수 수 제한 안쪽이다


def collect(context: JobContext, market: Market, now: dt.datetime) -> JobResult:
    """그 시장의 켜져 있는 관심종목(주식)의 공시를 받아 없는 것만 저장한다.

    종목 하나 단위로 커밋한다. 한 종목이 실패해도 나머지는 계속한다. 건수는 새로 넣은 것만 센다.
    """
    with context.session_factory() as session:
        days: int = settings.get(session, "backfill.disclosure_days")
        include = _rules(session, "disclosure.include")
        exclude = _rules(session, "disclosure.exclude")
        adapters = routing.route(session, DataKind.DISCLOSURES, market, SymbolKind.STOCK)
        symbol_ids = watch_stock_ids(session, market)
    if not adapters:
        # 키가 없는 어댑터는 미설정으로 두고 건너뛴다(코딩 규칙 5절). 실패로 치지 않는다
        logger.info("공시 %s 건너뜀: 설정된 어댑터가 없습니다", market)
        return JobResult()
    backfill_since = _backfill_since(now, days)
    results = []
    for symbol_id in symbol_ids:
        with context.session_factory() as session:
            results.append(
                _collect_symbol(session, symbol_id, adapters, backfill_since, include, exclude)
            )
    return merge_results(*results)


def _rules(session: Session, key: str) -> dict[str, list[str]]:
    """설정 `disclosure.include`나 `disclosure.exclude`를 읽어 모양을 확인하고 돌려준다.

    값은 `{어댑터 이름: [글자, ...]}`다. 모양이 다르면 `ValueError`로 그 실행을 끝낸다. 그대로
    쓰면 문자열 값은 글자 하나하나가, 빈 문자열은 모든 제목이 걸려 공시를 조용히 빠뜨린다.
    """
    value: Any = settings.get(session, key)
    if not isinstance(value, dict):
        raise ValueError(f"설정 {key}는 어댑터 이름별 목록이어야 합니다: {value!r}")
    for name, rules in value.items():
        if not isinstance(rules, list):
            raise ValueError(f"설정 {key}의 {name} 값은 목록이어야 합니다: {rules!r}")
        for rule in rules:
            if not isinstance(rule, str) or not rule:
                raise ValueError(
                    f"설정 {key}의 {name} 목록에는 빈 값이 아닌 문자열만 둘 수 있습니다: {rule!r}"
                )
    return value


def _backfill_since(now: dt.datetime, days: int) -> dt.datetime:
    """처음 받을 때의 기준 시각. 한국 날짜로 `days`일 전의 0시다."""
    day = now.astimezone(KST).date() - dt.timedelta(days=days)
    return dt.datetime.combine(day, dt.time(), tzinfo=KST).astimezone(dt.UTC)


def _collect_symbol(
    session: Session,
    symbol_id: int,
    adapters: list[Adapter],
    backfill_since: dt.datetime,
    include: dict[str, list[str]],
    exclude: dict[str, list[str]],
) -> JobResult:
    """종목 하나를 받아 저장하고 커밋한다. 실패하면 되돌리고 실패 대상으로 돌려준다."""
    symbol = session.get_one(models.Symbol, symbol_id)
    target = f"{symbol.market}:{symbol.code}"
    used: list[str] = []
    try:
        corp_id = ensure_identifier(session, symbol, adapters)
        if corp_id is None:
            logger.info("공시 %s 건너뜀: 기업 식별자를 찾지 못했습니다", target)
            return JobResult()
        # 찾은 식별자는 공시를 받다 실패해도 남긴다
        session.commit()
        adapter, items, skipped = fetch_first(
            "공시",
            symbol,
            adapters,
            used,
            lambda adapter: _fetch(session, symbol, corp_id, adapter, backfill_since),
        )
    except AdapterError as exc:
        session.rollback()
        logger.warning("공시 %s 실패: %s", target, exc)
        return JobResult(
            failed_targets=(target,),
            adapters=tuple(used),
            error_kind=exc.kind,
            raw_response=exc.raw_response if isinstance(exc, FormatChangedError) else None,
            format_changes=format_changes_from(exc),
        )
    # 두 설정을 모두 적용한다. 받을 서식에 들었어도 제외 규칙에 걸리면 저장하지 않는다
    forms, rules = include.get(adapter.name), exclude.get(adapter.name, [])
    kept = [item for item in items if _included(item, forms) and not _excluded(item, rules)]
    row_count = _store(session, symbol.id, adapter.name, kept)
    session.commit()
    return JobResult(
        row_count=row_count,
        adapters=tuple(used),
        error_kind=None if skipped is None else skipped.kind,
        raw_response=None if skipped is None else skipped.raw_response,
        format_changes=format_changes_from(skipped),
    )


def _fetch(
    session: Session,
    symbol: models.Symbol,
    corp_id: str,
    adapter: Adapter,
    backfill_since: dt.datetime,
) -> list[domain.Disclosure]:
    """어댑터 하나에서 그 종목의 공시를 받는다.

    기준 시각은 그 종목·그 어댑터로 저장한 마지막 접수 시각이고, 없으면 `backfill_since`다.
    마지막 접수 시각이 `backfill_since`보다 오래됐으면(오래 꺼 두었던 종목) `backfill_since`다.
    """
    # 공시 연결 설정에 적힌 어댑터는 공시 기능을 구현한다
    source = cast(DisclosureSource, adapter)
    last_filed_at = session.scalar(
        select(func.max(models.Disclosure.filed_at)).where(
            models.Disclosure.symbol_id == symbol.id,
            models.Disclosure.source == adapter.name,
        )
    )
    since = backfill_since if last_filed_at is None else max(last_filed_at, backfill_since)
    return source.disclosures(corp_id, since)


def _form_matches(form_type: str, forms: list[str]) -> bool:
    """서식이 목록의 값과 같거나 그 정정본(값 + `/A`)인지.

    `DEFA14A`(`DEF 14A`)나 `424B2`(`4`)처럼 앞부분만 비슷한 서식은 다른 것이다.
    """
    return form_type in forms or form_type.removesuffix(AMENDMENT_SUFFIX) in forms


def _included(item: domain.Disclosure, forms: list[str] | None) -> bool:
    """받을 공시인지. 그 어댑터에 받을 서식 목록이 없으면(`None`) 모두 받는다.

    목록이 있으면 서식이 맞는 것만 받는다. 서식이 없는 공시는 맞는지 알 수 없어 받지 않는다.
    """
    if forms is None:
        return True
    return item.form_type is not None and _form_matches(item.form_type, forms)


def _excluded(item: domain.Disclosure, rules: list[str]) -> bool:
    """저장하지 않는 공시인지. 서식이 없는 공시(국내)는 제목에 그 글자가 들어 있는지로 본다.

    서식이 있는 공시(미국)는 서식이 같은지로 본다. 제목으로 보면 `3`이 `S-3`까지 거른다.
    초기값에는 미국 규칙이 없지만 이전 초기값(`edgar`: `3`, `4`, `5`, `144`)이 DB에 남아 있을 수
    있다.
    """
    if item.form_type is None:
        return any(rule in item.title for rule in rules)
    return _form_matches(item.form_type, rules)


def _store(session: Session, symbol_id: int, source: str, items: list[domain.Disclosure]) -> int:
    """그 종목에 `(source, source_id)`가 아직 없는 공시만 넣고 넣은 건수를 돌려준다.

    커밋하지 않는다. 다른 종목에 저장된 같은 접수번호는 이 종목에도 넣는다(한 회사의 두 종목).
    """
    source_ids = list(dict.fromkeys(item.source_id for item in items))
    # 마지막 접수 시각부터 다시 받으므로 이미 저장한 건이 겹쳐 온다
    stored: set[str] = set()
    for start in range(0, len(source_ids), ID_CHUNK):
        stored.update(
            session.scalars(
                select(models.Disclosure.source_id).where(
                    models.Disclosure.symbol_id == symbol_id,
                    models.Disclosure.source == source,
                    models.Disclosure.source_id.in_(source_ids[start : start + ID_CHUNK]),
                )
            )
        )
    row_count = 0
    for item in items:
        if item.source_id in stored:
            continue
        stored.add(item.source_id)  # 받은 목록 안에서 같은 번호가 또 나와도 한 번만 넣는다
        session.add(
            models.Disclosure(
                symbol_id=symbol_id,
                source=source,
                source_id=item.source_id,
                title=item.title,
                form_type=item.form_type,
                filed_at=item.filed_at,
                url=item.url,
            )
        )
        row_count += 1
    return row_count
