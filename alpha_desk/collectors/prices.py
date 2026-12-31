"""일봉 수집. DB 명세(DG02) 3.1절·5절과 어댑터 명세(DG01) 5절을 따른다."""

import datetime as dt
import logging
from typing import cast

from sqlalchemy import delete, or_, select, union
from sqlalchemy.orm import Session

from alpha_desk import routing, settings
from alpha_desk.adapters.kiwoom import US_EXCHANGES, KiwoomAdapter
from alpha_desk.collectors import (
    JobContext,
    JobResult,
    format_changes_from,
    merge_results,
    years_before,
)
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    DailyBar,
    DataKind,
    ErrorKind,
    FormatChangedError,
    Market,
    NotSupportedError,
    SectorGroupKind,
    SymbolKind,
    TemporaryError,
)
from alpha_desk.models import PriceDaily, SectorGroup, SectorMember, Symbol, SymbolCode
from alpha_desk.ports import Adapter, DailyBarSource

logger = logging.getLogger(__name__)

OVERLAP_DAYS = 5  # 수집할 때마다 다시 받아 덮어쓰는 최근 거래일 수
ADJUSTED_TOLERANCE_PCT = 0.01  # 기준 날짜의 종가가 이보다 크게 다르면 수정주가가 바뀐 것으로 본다


def collect(context: JobContext, market: Market, today: dt.date) -> JobResult:
    """그 시장의 지수, 켜져 있는 관심종목, 섹터 그룹 종목의 일봉을 `today`까지 받아 저장한다.

    섹터 그룹 종목은 켜진 `etf`·`custom` 그룹의 대표 ETF와 구성 종목 가운데 켜진 종목이다.
    테마의 구성 종목은 받지 않는다(DB 명세 5절). 종목 하나 단위로 커밋한다. 한 종목이
    실패해도 나머지는 계속한다.
    """
    priced_group = SectorGroup.is_active & SectorGroup.kind.in_(
        (SectorGroupKind.ETF, SectorGroupKind.CUSTOM)
    )
    group_symbol_ids = union(
        select(SectorGroup.etf_symbol_id).where(priced_group),
        select(SectorMember.symbol_id)
        .join(SectorGroup, SectorGroup.id == SectorMember.group_id)
        .where(priced_group),
    )
    with context.session_factory() as session:
        years: int = settings.get(session, "backfill.years")
        symbol_ids = session.scalars(
            select(Symbol.id)
            .where(
                Symbol.market == market,
                or_(
                    Symbol.kind == SymbolKind.INDEX,
                    Symbol.is_active & (Symbol.is_watch | Symbol.id.in_(group_symbol_ids)),
                ),
            )
            .order_by(Symbol.id)
        ).all()
    backfill_start = years_before(today, years)
    results = []
    for symbol_id in symbol_ids:
        with context.session_factory() as session:
            results.append(_collect_symbol(session, symbol_id, backfill_start, today))
    return merge_results(*results)


def _collect_symbol(
    session: Session, symbol_id: int, backfill_start: dt.date, today: dt.date
) -> JobResult:
    """종목 하나를 받아 저장하고 커밋한다. 실패하면 되돌리고 실패 대상으로 돌려준다."""
    symbol = session.get_one(Symbol, symbol_id)
    target = f"{symbol.market}:{symbol.code}"
    if symbol.price_source is not None and routing.get(symbol.price_source) is None:
        # 오타나 지워진 어댑터다. 조용히 건너뛰면 일봉이 계속 비므로 실패로 드러낸다
        logger.warning("일봉 %s 실패: 등록되지 않은 출처 %s", target, symbol.price_source)
        return JobResult(failed_targets=(target,))
    adapters = _sources(session, symbol)
    if not adapters:
        # 키가 없는 어댑터는 미설정으로 두고 건너뛴다(코딩 규칙 5절). 실패로 치지 않는다
        logger.info("일봉 %s 건너뜀: 설정된 어댑터가 없습니다", target)
        return JobResult()
    used: list[str] = []
    try:
        row_count, skipped = _load_from_sources(
            session, symbol, adapters, backfill_start, today, used
        )
    except AdapterError as exc:
        session.rollback()
        logger.warning("일봉 %s 실패: %s", target, exc)
        return JobResult(
            failed_targets=(target,),
            adapters=tuple(used),
            error_kind=exc.kind,
            raw_response=exc.raw_response if isinstance(exc, FormatChangedError) else None,
            format_changes=format_changes_from(exc),
        )
    if row_count is None:
        session.rollback()
        logger.warning("일봉 %s 실패: 어느 어댑터에도 자료가 없습니다", target)
        return JobResult(
            failed_targets=(target,), adapters=tuple(used), error_kind=ErrorKind.NOT_SUPPORTED
        )
    session.commit()
    return JobResult(
        row_count=row_count,
        adapters=tuple(used),
        error_kind=None if skipped is None else skipped.kind,
        raw_response=None if skipped is None else skipped.raw_response,
        format_changes=format_changes_from(skipped),
    )


def _load_from_sources(
    session: Session,
    symbol: Symbol,
    adapters: list[Adapter],
    backfill_start: dt.date,
    today: dt.date,
    used: list[str],
) -> tuple[int | None, FormatChangedError | None]:
    """출처를 순서대로 시도해 처음 자료를 준 어댑터의 일봉을 저장하고 건수를 돌려준다.

    자료 없음, `NotSupportedError`, `FormatChangedError`일 때만 다음 어댑터로 넘어간다.
    `AuthError`와 `TemporaryError`는 그대로 낸다. 일시 장애로 출처가 예비 어댑터에 굳지 않게
    그 종목은 다음 실행에서 다시 시도한다(어댑터 명세 5절).

    쓴 어댑터 이름은 `used`에 더한다. 건수와 함께, 앞 어댑터가 낸 형식 변경 오류가 있으면
    그것을 돌려준다. 어느 어댑터에도 자료가 없으면 건수가 `None`이고, 넘어간 원인이 오류였으면
    그 오류를 낸다(형식 변경 오류를 앞세운다).
    """
    skipped: NotSupportedError | FormatChangedError | None = None
    for index, adapter in enumerate(adapters):
        used.append(adapter.name)
        try:
            row_count = _load(session, symbol, adapter, backfill_start, today)
        except (NotSupportedError, FormatChangedError) as exc:
            if not isinstance(skipped, FormatChangedError):
                skipped = exc
            cause = str(exc)
        except (AuthError, TemporaryError) as exc:
            if isinstance(skipped, FormatChangedError):
                # 앞 어댑터의 형식 변경을 이력에 남기는 것이 먼저다
                logger.warning("일봉 %s:%s: %s", symbol.market, symbol.code, exc)
                raise skipped from exc
            raise
        else:
            if row_count is not None:
                symbol.price_source = adapter.name
                return row_count, skipped if isinstance(skipped, FormatChangedError) else None
            cause = "자료 없음"
        if index + 1 < len(adapters):
            logger.warning(
                "일봉 %s:%s: %s에서 받지 못해 다음 어댑터로 넘어갑니다(%s)",
                symbol.market,
                symbol.code,
                adapter.name,
                cause,
            )
    if skipped is not None:
        raise skipped
    return None, None


def _sources(session: Session, symbol: Symbol) -> list[Adapter]:
    """이 종목의 일봉을 받을 어댑터. 출처가 기록된 종목은 그 어댑터만 쓴다.

    설정된 어댑터가 없으면 빈 목록이다. 기록된 출처가 등록 표에 없는 경우는 부르는 쪽이 먼저 거른다.
    """
    if symbol.price_source is None:
        market, kind = Market(symbol.market), SymbolKind(symbol.kind)
        return routing.route(session, DataKind.DAILY_BARS, market, kind)
    adapter = routing.get(symbol.price_source)
    if adapter is None or not adapter.available():
        return []
    return [adapter]


def _load(
    session: Session, symbol: Symbol, adapter: Adapter, backfill_start: dt.date, today: dt.date
) -> int | None:
    """어댑터 하나로 받아 저장하고 건수를 돌려준다. 커밋하지 않는다.

    일봉이 하나도 없는 종목에 자료가 오지 않으면 `None`이다. 일봉이 있는 종목은 받은 것이
    없어도 0이다(저장된 일봉은 그대로 둔다).
    """
    stored = session.execute(
        select(PriceDaily.date, PriceDaily.close)
        .where(PriceDaily.symbol_id == symbol.id)
        .order_by(PriceDaily.date.desc())
        .limit(OVERLAP_DAYS + 1)
    ).all()
    if len(stored) > OVERLAP_DAYS:
        # 뒤에서 여섯 번째 날짜가 기준이다. 이 날의 종가로 수정주가가 바뀌었는지 본다
        base_date, base_close = stored[-1]
        bars = _fetch(session, symbol, adapter, base_date, today)
        if not bars:
            return 0
        base = next((bar for bar in bars if bar.date == base_date), None)
        if base is not None and not _changed(base_close, base.close):
            recent = [bar for bar in bars if bar.date > base_date]
            for bar in recent:
                session.merge(_row(symbol.id, bar))
            return len(recent)
        logger.info(
            "일봉 %s:%s: %s 종가가 저장값과 맞지 않아 전체를 다시 받습니다",
            symbol.market,
            symbol.code,
            base_date,
        )
    # 처음 적재와 전체 재적재. 저장된 날짜가 다섯 이하면 기준 날짜가 없으므로 처음처럼 받는다
    bars = _fetch(session, symbol, adapter, backfill_start, today)
    if not bars:
        return 0 if stored else None
    session.execute(delete(PriceDaily).where(PriceDaily.symbol_id == symbol.id))
    session.add_all(_row(symbol.id, bar) for bar in bars)
    return len(bars)


def _changed(stored_close: float, new_close: float) -> bool:
    """종가의 차이가 허용 범위를 넘는지. 정확히 허용 범위면 바뀌지 않은 것이다."""
    if stored_close == 0:
        return new_close != 0
    diff_pct = abs(new_close - stored_close) / abs(stored_close) * 100
    # 부동소수 오차로 경계가 흔들리지 않게 반올림해 비교한다
    return round(diff_pct, 8) > ADJUSTED_TOLERANCE_PCT


def _row(symbol_id: int, bar: DailyBar) -> PriceDaily:
    return PriceDaily(
        symbol_id=symbol_id,
        date=bar.date,
        open=bar.open,
        high=bar.high,
        low=bar.low,
        close=bar.close,
        volume=bar.volume,
        trade_value=bar.trade_value,
    )


def _fetch(
    session: Session, symbol: Symbol, adapter: Adapter, start: dt.date, end: dt.date
) -> list[DailyBar]:
    """제공자 코드를 찾아 일봉을 받는다. `symbol_code`에 없으면 공통 코드를 그대로 넘긴다."""
    # 일봉 연결 설정에 적힌 어댑터는 일봉 기능을 구현한다
    source = cast(DailyBarSource, adapter)
    market, kind = Market(symbol.market), SymbolKind(symbol.kind)
    provider_code = session.get(SymbolCode, (symbol.id, adapter.name))
    if provider_code is not None:
        return source.daily_bars(market, kind, provider_code.code, start, end)
    if adapter.name != KiwoomAdapter.name or market != Market.US or kind == SymbolKind.INDEX:
        return source.daily_bars(market, kind, symbol.code, start, end)
    # 키움의 미국 종목은 거래소를 알아야 한다. 조회되는 거래소를 찾아 저장해 둔다
    for exchange in US_EXCHANGES:
        code = f"{exchange}:{symbol.code}"
        bars = source.daily_bars(market, kind, code, start, end)
        if bars:
            session.add(SymbolCode(symbol_id=symbol.id, adapter=adapter.name, code=code))
            return bars
    return []
