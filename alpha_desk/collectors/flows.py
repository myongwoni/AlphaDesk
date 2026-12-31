"""수급 수집. DB 명세(DG02) 3.1절·5절과 어댑터 명세(DG01) 3절·5절을 따른다."""

import datetime as dt
import logging
from collections.abc import Callable
from typing import cast

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from alpha_desk import routing, settings
from alpha_desk.collectors import (
    JobContext,
    JobResult,
    format_changes_from,
    merge_results,
    years_before,
)
from alpha_desk.domain import (
    AdapterError,
    DataKind,
    FormatChangedError,
    InvestorFlow,
    Market,
    SymbolKind,
)
from alpha_desk.models import InvestorFlowDaily, PriceDaily, Symbol, SymbolCode
from alpha_desk.ports import Adapter, InvestorFlowSource

logger = logging.getLogger(__name__)


MARKET_FIRST_DAYS = 5  # 시장 수급을 처음 받을 때의 거래일 수(하루 1회 호출이다)

# 어댑터와 제공자 코드를 받아 수급을 돌려주는 호출
type Fetch = Callable[[InvestorFlowSource, str], list[InvestorFlow]]


def collect(context: JobContext, today: dt.date) -> JobResult:
    """켜져 있는 국내 관심종목(주식)의 투자자별 순매수를 `today`까지 받아 저장한다.

    이어서 켜져 있는 국내 지수(KOSPI, KOSDAQ)에 그 시장 전체의 순매수를 받아 저장한다.
    종목·지수 하나 단위로 커밋한다. 하나가 실패해도 나머지는 계속한다.
    """
    with context.session_factory() as session:
        years: int = settings.get(session, "backfill.years")
        adapters = routing.route(session, DataKind.INVESTOR_FLOWS, Market.KR, SymbolKind.STOCK)
        symbol_ids = session.scalars(
            select(Symbol.id)
            .where(
                Symbol.market == Market.KR,
                Symbol.kind == SymbolKind.STOCK,
                Symbol.is_watch & Symbol.is_active,
            )
            .order_by(Symbol.id)
        ).all()
        index_ids = session.scalars(
            select(Symbol.id)
            .where(Symbol.market == Market.KR, Symbol.kind == SymbolKind.INDEX, Symbol.is_active)
            .order_by(Symbol.id)
        ).all()
    if not adapters:
        # 키가 없는 어댑터는 미설정으로 두고 건너뛴다(코딩 규칙 5절). 실패로 치지 않는다
        logger.info("수급 건너뜀: 설정된 어댑터가 없습니다")
        return JobResult()
    backfill_start = years_before(today, years)
    results = []
    for symbol_id in symbol_ids:
        with context.session_factory() as session:
            results.append(_collect_symbol(session, symbol_id, adapters, backfill_start, today))
    for index_id in index_ids:
        with context.session_factory() as session:
            results.append(_collect_market(session, index_id, adapters))
    return merge_results(*results)


def _last_date(session: Session, symbol_id: int) -> dt.date | None:
    return session.scalar(
        select(func.max(InvestorFlowDaily.date)).where(InvestorFlowDaily.symbol_id == symbol_id)
    )


def _collect_symbol(
    session: Session,
    symbol_id: int,
    adapters: list[Adapter],
    backfill_start: dt.date,
    today: dt.date,
) -> JobResult:
    """종목 하나를 받아 저장하고 커밋한다. 실패하면 되돌리고 실패 대상으로 돌려준다."""
    symbol = session.get_one(Symbol, symbol_id)
    last_date = _last_date(session, symbol.id)
    # 마지막 저장일은 장중에 받은 잠정치일 수 있어 그날부터 다시 받아 덮어쓴다(DB 명세 5절)
    start = backfill_start if last_date is None else last_date
    if start > today:
        return JobResult()
    return _store(
        session,
        symbol,
        f"{symbol.market}:{symbol.code}",
        adapters,
        lambda source, code: source.investor_flows(code, start, today),
    )


def _collect_market(session: Session, symbol_id: int, adapters: list[Adapter]) -> JobResult:
    """지수 하나에 그 시장 전체의 수급을 받아 저장하고 커밋한다.

    응답에 날짜가 없고 휴장일에는 전 거래일 값이 오므로 그 지수의 일봉이 있는 날짜만 하루씩
    받는다. 마지막 저장일부터 다시 받고, 처음이면 최근 `MARKET_FIRST_DAYS`거래일만 받는다.
    """
    symbol = session.get_one(Symbol, symbol_id)
    last_date = _last_date(session, symbol.id)
    bar_dates = select(PriceDaily.date).where(PriceDaily.symbol_id == symbol.id)
    if last_date is None:
        bar_dates = bar_dates.order_by(PriceDaily.date.desc()).limit(MARKET_FIRST_DAYS)
    else:
        bar_dates = bar_dates.where(PriceDaily.date >= last_date)
    days = sorted(session.scalars(bar_dates))
    if not days:
        return JobResult()
    # 일봉 실패(`KR:KOSPI`)와 구별되게 적는다
    return _store(
        session,
        symbol,
        f"{symbol.market}:flow:{symbol.code}",
        adapters,
        lambda source, code: [source.market_flow(code, day) for day in days],
    )


def _store(
    session: Session, symbol: Symbol, target: str, adapters: list[Adapter], fetch: Fetch
) -> JobResult:
    """`fetch`로 받은 수급을 저장하고 커밋한다. 실패하면 되돌리고 실패 대상으로 돌려준다."""
    used: list[str] = []
    try:
        flows, skipped = _fetch(session, symbol, target, adapters, fetch, used)
    except AdapterError as exc:
        session.rollback()
        logger.warning("수급 %s 실패: %s", target, exc)
        return JobResult(
            failed_targets=(target,),
            adapters=tuple(used),
            error_kind=exc.kind,
            raw_response=exc.raw_response if isinstance(exc, FormatChangedError) else None,
            format_changes=format_changes_from(exc),
        )
    for flow in flows:
        session.merge(
            InvestorFlowDaily(
                symbol_id=symbol.id,
                date=flow.date,
                foreign_net=flow.foreign_net,
                institution_net=flow.institution_net,
                individual_net=flow.individual_net,
            )
        )
    session.commit()
    return JobResult(
        row_count=len(flows),
        adapters=tuple(used),
        error_kind=None if skipped is None else skipped.kind,
        raw_response=None if skipped is None else skipped.raw_response,
        format_changes=format_changes_from(skipped),
    )


def _fetch(
    session: Session,
    symbol: Symbol,
    target: str,
    adapters: list[Adapter],
    fetch: Fetch,
    used: list[str],
) -> tuple[list[InvestorFlow], FormatChangedError | None]:
    """어댑터를 순서대로 시도해 처음 응답한 것의 수급을 돌려준다. 빈 목록도 응답이다(휴일 등).

    쓴 어댑터 이름은 `used`에 더한다. 수급과 함께, 앞 어댑터가 낸 형식 변경 오류가 있으면
    그것을 돌려준다. 모두 오류면 그 오류를 낸다(형식 변경 오류를 앞세운다).
    """
    error: AdapterError | None = None
    for index, adapter in enumerate(adapters):
        used.append(adapter.name)
        # 수급 연결 설정에 적힌 어댑터는 수급 기능을 구현한다
        source = cast(InvestorFlowSource, adapter)
        # `symbol_code`에 없으면 공통 코드를 그대로 넘긴다
        provider_code = session.get(SymbolCode, (symbol.id, adapter.name))
        code = symbol.code if provider_code is None else provider_code.code
        try:
            flows = fetch(source, code)
        except AdapterError as exc:
            if not isinstance(error, FormatChangedError):
                error = exc
            if index + 1 < len(adapters):
                logger.warning(
                    "수급 %s: %s에서 받지 못해 다음 어댑터로 넘어갑니다(%s)",
                    target,
                    adapter.name,
                    exc,
                )
        else:
            return flows, error if isinstance(error, FormatChangedError) else None
    assert error is not None  # 어댑터가 하나 이상이므로 여기까지 왔으면 오류가 있었다
    raise error
