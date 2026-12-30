"""재무 수집. DB 명세(DG02) 3.3절·5절과 어댑터 명세(DG01) 2절·5절을 따른다."""

import datetime as dt
import logging
from typing import cast

from sqlalchemy import select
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
from alpha_desk.ports import Adapter, FinancialSource

logger = logging.getLogger(__name__)

INCREMENTAL_YEARS = 1  # 재무가 있는 종목은 지난해부터 다시 받아 덮어쓴다

# `financial`의 고유 키에서 종목을 뺀 것: (회계연도, 회계 기간, 계정)
type FinancialKey = tuple[int, str, str]


def collect(context: JobContext, now: dt.datetime, *, only_new: bool = False) -> JobResult:
    """두 시장의 켜져 있는 관심종목(주식)의 재무를 받아 덮어쓴다.

    종목 하나 단위로 커밋한다. 한 종목이 실패해도 나머지는 계속한다. 건수는 넣거나 덮어쓴 행 수다.
    `only_new`이면 재무 행이 하나도 없는 종목만 받는다. 종목을 등록한 직후에 쓴다.
    """
    this_year = now.astimezone(KST).year
    results = []
    for market in Market:
        with context.session_factory() as session:
            years: int = settings.get(session, "backfill.years")
            adapters = routing.route(session, DataKind.FINANCIALS, market, SymbolKind.STOCK)
            symbol_ids = watch_stock_ids(session, market)
            if only_new:
                loaded = set(session.scalars(select(models.Financial.symbol_id).distinct()))
                symbol_ids = [symbol_id for symbol_id in symbol_ids if symbol_id not in loaded]
        if not adapters:
            # 키가 없는 어댑터는 미설정으로 두고 건너뛴다(코딩 규칙 5절). 실패로 치지 않는다
            logger.info("재무 %s 건너뜀: 설정된 어댑터가 없습니다", market)
            continue
        for symbol_id in symbol_ids:
            with context.session_factory() as session:
                results.append(_collect_symbol(session, symbol_id, adapters, this_year, years))
    return merge_results(*results)


def _collect_symbol(
    session: Session, symbol_id: int, adapters: list[Adapter], this_year: int, years: int
) -> JobResult:
    """종목 하나를 받아 저장하고 커밋한다. 실패하면 되돌리고 실패 대상으로 돌려준다."""
    symbol = session.get_one(models.Symbol, symbol_id)
    target = f"{symbol.market}:{symbol.code}"
    used: list[str] = []
    try:
        corp_id = ensure_identifier(session, symbol, adapters)
        if corp_id is None:
            logger.info("재무 %s 건너뜀: 기업 식별자를 찾지 못했습니다", target)
            return JobResult()
        # 찾은 식별자는 재무를 받다 실패해도 남긴다
        session.commit()
        has_rows = session.scalar(
            select(models.Financial.symbol_id)
            .where(models.Financial.symbol_id == symbol.id)
            .limit(1)
        )
        start_year = this_year - (years if has_rows is None else INCREMENTAL_YEARS)
        adapter, items, skipped = fetch_first(
            "재무",
            symbol,
            adapters,
            used,
            # 재무 연결 설정에 적힌 어댑터는 재무 기능을 구현한다
            lambda adapter: cast(FinancialSource, adapter).financials(corp_id, start_year),
        )
    except AdapterError as exc:
        session.rollback()
        logger.warning("재무 %s 실패: %s", target, exc)
        return JobResult(
            failed_targets=(target,),
            adapters=tuple(used),
            error_kind=exc.kind,
            raw_response=exc.raw_response if isinstance(exc, FormatChangedError) else None,
            format_changes=format_changes_from(exc),
        )
    row_count = _store(session, symbol.id, adapter.name, items)
    session.commit()
    return JobResult(
        row_count=row_count,
        adapters=tuple(used),
        error_kind=None if skipped is None else skipped.kind,
        raw_response=None if skipped is None else skipped.raw_response,
        format_changes=format_changes_from(skipped),
    )


def _store(session: Session, symbol_id: int, source: str, items: list[domain.FinancialItem]) -> int:
    """받은 값으로 덮어쓰고, 받은 범위의 옛 행을 지운 뒤 저장한 행 수를 돌려준다. 커밋하지 않는다.

    받은 범위는 받은 결과의 가장 이른 회계연도 이후다. 요청한 시작 연도가 아니라 결과에서 구한다
    (미국 회사는 회계연도가 달력보다 앞설 수 있다). 그 범위의 행 가운데 새 결과에 없는 것은
    분기 값이 연간 값으로 바뀌었거나 회계연도 표기가 바뀐 옛 행이므로 지운다.
    결과가 비어 있으면 아무것도 지우지 않는다.
    """
    # 같은 키가 두 번 오면 뒤의 것을 쓴다
    received: dict[FinancialKey, domain.FinancialItem] = {
        (item.fiscal_year, item.fiscal_period, item.account): item for item in items
    }
    if not received:
        return 0
    first_year = min(fiscal_year for fiscal_year, _, _ in received)
    stored: dict[FinancialKey, models.Financial] = {
        (row.fiscal_year, row.fiscal_period, row.account): row
        for row in session.scalars(
            select(models.Financial).where(
                models.Financial.symbol_id == symbol_id,
                models.Financial.fiscal_year >= first_year,
            )
        )
    }
    for key, row in stored.items():
        if key not in received:
            session.delete(row)
    for key, item in received.items():
        row = stored.get(key)
        if row is None:
            row = models.Financial(
                symbol_id=symbol_id,
                fiscal_year=item.fiscal_year,
                fiscal_period=item.fiscal_period,
                account=item.account,
            )
            session.add(row)
        row.period_end = item.period_end
        row.value = item.value
        row.currency = item.currency
        row.source = source
    return len(received)
