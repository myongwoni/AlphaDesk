"""수집 작업. 작업 함수가 받는 값과 돌려주는 값을 여기에 둔다.

작업 실행 틀(`scheduler.py`)이 이 계층을 부른다. 두 형식을 여기에 두어야 서로 가져오지 않는다.
"""

import datetime as dt
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import cast
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from alpha_desk.config import Config
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    ErrorKind,
    FormatChangedError,
    Market,
    SymbolKind,
    TemporaryError,
)
from alpha_desk.models import Symbol
from alpha_desk.ports import Adapter, CompanySource

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
# 시장의 현지 시간대. 기대 거래일과 브리핑 날짜의 기준이다
MARKET_ZONES = {Market.KR: KST, Market.US: ZoneInfo("America/New_York")}
MARKET_CLOSE_HOUR = 16  # 현지 시각으로 이때 거래일이 바뀐다고 본다(두 시장 모두)
# 시장별로 기업 식별자를 두는 `symbol`의 컬럼
IDENTIFIER_COLUMNS = {Market.KR: "dart_corp_code", Market.US: "sec_cik"}


@dataclass(frozen=True)
class JobContext:
    config: Config
    session_factory: sessionmaker[Session]


@dataclass(frozen=True)
class FormatChange:
    """형식 변경 한 건. 형식 변경 알림의 재료다."""

    adapter: str  # 어댑터 이름
    cause: str  # 어댑터가 비밀값을 가려 만든 원인 문구(`AdapterError.cause`)


@dataclass(frozen=True)
class JobResult:
    row_count: int = 0
    failed_targets: tuple[str, ...] = ()
    adapters: tuple[str, ...] = ()  # 쓴 어댑터 이름. 수집 이력의 `adapter`에 쉼표로 이어 적는다
    # 실패한 대상의 오류 종류. 여럿이면 `ERROR_KIND_ORDER`에서 앞선 것이다.
    # 형식 변경은 다른 어댑터가 대신 받아 실패 대상이 없어도 남긴다(어댑터 명세 5절)
    error_kind: ErrorKind | None = None
    raw_response: str | None = None  # 형식 변경 오류의 원본 응답
    # 형식 변경을 낸 어댑터와 원인. `raw_response`를 싣는 곳에서 함께 싣는다.
    # 원본 응답은 합칠 때 하나만 남지만 이것은 모두 남는다
    format_changes: tuple[FormatChange, ...] = ()
    notes: tuple[str, ...] = ()  # 수집 이력의 `error_message`에 덧붙일 문구(알림 실패 등)


# 오류 종류가 여럿일 때 수집 이력에 남길 순서
ERROR_KIND_ORDER = (
    ErrorKind.FORMAT_CHANGED,
    ErrorKind.AUTH,
    ErrorKind.TEMPORARY,
    ErrorKind.NOT_SUPPORTED,
)


def years_before(day: dt.date, years: int) -> dt.date:
    """과거 적재를 시작할 날짜."""
    try:
        return day.replace(year=day.year - years)
    except ValueError:  # 2월 29일에서 평년으로 가는 경우
        return day.replace(year=day.year - years, day=28)


def expected_day(market: Market, now: dt.datetime) -> dt.date:
    """지금 그 시장에서 마지막으로 끝난(또는 끝났어야 할) 거래일.

    그 시장 현지 시각 16시에 날이 바뀌고, 주말이면 앞선 금요일이다. 공휴일은 모른다(휴장일에는
    지수의 마지막 일봉 날짜가 이 값보다 앞선다).
    """
    local = now.astimezone(MARKET_ZONES[market])
    day = (local - dt.timedelta(hours=MARKET_CLOSE_HOUR)).date()
    while day.weekday() >= 5:
        day -= dt.timedelta(days=1)
    return day


def trailing_return(closes: Sequence[float], days: int) -> float | None:
    """오름차순 종가 목록의 마지막 값이 `days`개 앞의 값보다 몇 % 올랐는지.

    종가가 `days + 1`개보다 적거나 기준 종가가 0 이하면 `None`이다. 섹터 수집과 주도주 판정이
    함께 쓴다.
    """
    if days < 1 or len(closes) < days + 1:
        return None
    base = closes[-1 - days]
    if base <= 0:
        return None
    return (closes[-1] / base - 1) * 100


def format_changes_from(error: AdapterError | None) -> tuple[FormatChange, ...]:
    """오류가 형식 변경이면 `JobResult.format_changes`에 실을 값을, 아니면 빈 값을 돌려준다."""
    if isinstance(error, FormatChangedError):
        return (FormatChange(error.adapter, error.cause),)
    return ()


def merge_results(*results: JobResult) -> JobResult:
    """한 작업이 차례로 실행한 단계들의 결과를 하나로 합친다.

    오류 종류와 원본 응답은 `ERROR_KIND_ORDER`에서 앞선 것을 쓰고, 같으면 먼저 나온 것을 쓴다.
    같은 대상이 여러 단계에서 실패하면 한 번만 남긴다. 형식 변경과 덧붙일 문구는 나온 순서대로
    모두 이어 붙이고 같은 것은 한 번만 남긴다.
    """
    failed = [result for result in results if result.error_kind in ERROR_KIND_ORDER]
    failed.sort(key=lambda result: ERROR_KIND_ORDER.index(result.error_kind))  # 안정 정렬
    targets = (target for result in results for target in result.failed_targets)
    changes = (change for result in results for change in result.format_changes)
    return JobResult(
        row_count=sum(result.row_count for result in results),
        failed_targets=tuple(dict.fromkeys(targets)),
        adapters=tuple(dict.fromkeys(name for result in results for name in result.adapters)),
        error_kind=failed[0].error_kind if failed else None,
        raw_response=next((r.raw_response for r in failed if r.raw_response is not None), None),
        format_changes=tuple(dict.fromkeys(changes)),
        notes=tuple(dict.fromkeys(note for result in results for note in result.notes)),
    )


def blocks_adapter(error: AdapterError) -> bool:
    """같은 어댑터를 더 불러도 소용없는 오류면 참이다. 인증 오류와 호출 한도 초과(HTTP 429)다.

    한도 초과는 일시 오류로 오며 따로 표시가 없어 원인 문구로 가린다. 공용 호출부와 어댑터 모두
    원인에 `HTTP 429`를 적는다.
    """
    return isinstance(error, AuthError) or (
        isinstance(error, TemporaryError) and "HTTP 429" in error.cause
    )


def blocked_result(session: Session, symbol_ids: Sequence[int]) -> JobResult:
    """어댑터가 막혀 부르지 않은 종목들을 실패 대상으로 돌려준다. 오류 종류는 막은 종목이 남긴다."""
    rows = session.execute(
        select(Symbol.market, Symbol.code).where(Symbol.id.in_(symbol_ids)).order_by(Symbol.id)
    )
    return JobResult(failed_targets=tuple(f"{market}:{code}" for market, code in rows))


def watch_stock_ids(session: Session, market: Market) -> Sequence[int]:
    """그 시장의 켜져 있는 관심종목 가운데 주식의 id. 공시와 재무 수집의 대상이다."""
    return session.scalars(
        select(Symbol.id)
        .where(
            Symbol.market == market,
            Symbol.kind == SymbolKind.STOCK,
            Symbol.is_watch & Symbol.is_active,
        )
        .order_by(Symbol.id)
    ).all()


def fetch_first[T](
    label: str,
    symbol: Symbol,
    adapters: list[Adapter],
    used: list[str],
    call: Callable[[Adapter], T],
) -> tuple[Adapter, T, FormatChangedError | None]:
    """어댑터를 순서대로 `call`에 넘겨 처음 응답한 어댑터와 그 결과를 돌려준다. 빈 결과도 응답이다.

    쓴 어댑터 이름은 `used`에 더한다. 앞 어댑터가 낸 형식 변경 오류가 있으면 함께 돌려준다.
    모두 오류면 그 오류를 낸다(형식 변경 오류를 앞세운다). `label`은 로그에 적을 데이터 이름이다.
    """
    error: AdapterError | None = None
    for index, adapter in enumerate(adapters):
        used.append(adapter.name)
        try:
            result = call(adapter)
        except AdapterError as exc:
            if not isinstance(error, FormatChangedError):
                error = exc
            if index + 1 < len(adapters):
                logger.warning(
                    "%s %s:%s: %s에서 받지 못해 다음 어댑터로 넘어갑니다(%s)",
                    label,
                    symbol.market,
                    symbol.code,
                    adapter.name,
                    exc,
                )
        else:
            return adapter, result, error if isinstance(error, FormatChangedError) else None
    assert error is not None  # 어댑터가 하나 이상이므로 여기까지 왔으면 오류가 있었다
    raise error


def ensure_identifier(session: Session, symbol: Symbol, adapters: list[Adapter]) -> str | None:
    """종목의 기업 식별자(DART 고유번호, SEC CIK)를 돌려준다. 공시와 재무 수집이 함께 쓴다.

    비어 있으면 어댑터의 `company()`로 찾아 종목에 적는다(이름은 바꾸지 않는다). 커밋은 부르는
    쪽에서 한다. 찾지 못하면 `None`이다. 어댑터가 오류를 내면 다음 어댑터로 넘어가고, 식별자를
    얻지 못한 채 끝나면 그 오류를 낸다(형식 변경 오류를 앞세운다).
    찾는 사이에 다른 곳(관리 화면)에서 식별자를 저장했으면 덮어쓰지 않고 그 값을 돌려준다.
    """
    market = Market(symbol.market)
    column = IDENTIFIER_COLUMNS[market]
    identifier: str | None = getattr(symbol, column)
    if identifier:
        return identifier
    error: AdapterError | None = None
    for adapter in adapters:
        # 공시·재무 연결 설정에 적힌 어댑터는 기업 조회를 구현한다
        source = cast(CompanySource, adapter)
        try:
            company = source.company(market, symbol.code)
        except AdapterError as exc:
            logger.warning("기업 조회 %s:%s: %s 실패(%s)", market, symbol.code, adapter.name, exc)
            if not isinstance(error, FormatChangedError):
                error = exc
            continue
        if company is not None:
            # 비어 있을 때만 쓴다. 쓴 뒤 다시 읽어 실제로 저장된 값을 돌려준다
            stored = getattr(Symbol, column)
            session.execute(
                update(Symbol)
                .where(Symbol.id == symbol.id, stored.is_(None) | (stored == ""))
                .values({column: company.identifier})
            )
            session.refresh(symbol)
            return getattr(symbol, column)
    if error is not None:
        raise error
    return None
