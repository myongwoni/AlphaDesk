"""섹터 수집. 주도 섹터 명세(DG04) 4절·5절과 DB 명세(DG02) 3.2절·5절을 따른다."""

import datetime as dt
import logging
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import delete, func, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from alpha_desk import domain, models, routing, settings
from alpha_desk.collectors import (
    KST,
    JobContext,
    JobResult,
    blocks_adapter,
    format_changes_from,
    merge_results,
    trailing_return,
)
from alpha_desk.domain import (
    AdapterError,
    DataKind,
    FormatChangedError,
    Market,
    SectorGroupKind,
    SymbolKind,
)
from alpha_desk.ports import SectorSource

logger = logging.getLogger(__name__)

# 장중으로 보는 한국시간(평일). 이 사이에는 테마를 받지 않는다. 16시 정각부터 받는다
INTRADAY_START_HOUR = 8
INTRADAY_END_HOUR = 16
CHUNK = 500  # 한 번에 찾는 종목 수. SQLite의 변수 수 제한 안쪽이다
THEME_CURRENCY = "KRW"  # 자동 등록하는 테마 구성 종목의 통화
THEME_SKIP_PREFIX = "테마 수집 안 함: "


@dataclass(frozen=True, slots=True)
class _Series:
    """종목 하나의 일봉. 날짜 오름차순이고 `index`는 날짜가 몇 번째인지다."""

    closes: list[float]
    trade_values: list[int | None]
    index: dict[dt.date, int]


def collect(context: JobContext, market: Market, now: dt.datetime) -> JobResult:
    """그 시장의 테마를 받아 저장하고(국장만), `etf`·`custom` 그룹의 값을 일봉으로 계산해 저장한다.

    날짜의 기준은 `leading.benchmark` 지수의 일봉이다. 지수 일봉이 없으면 아무것도 하지 않는다.
    건수는 저장한 테마 수와 그룹 값을 저장한 날짜 수의 합이다.
    """
    with context.session_factory() as session:
        periods = _periods(session)
        index_dates = _index_dates(session, market)
    if not index_dates:
        logger.warning("섹터 %s 건너뜀: 기준 지수의 일봉이 없습니다", market)
        return JobResult()
    themes = _collect_themes(context, market, now, periods, index_dates[-1])
    return merge_results(themes, _compute_groups(context, market, periods, index_dates))


def _periods(session: Session) -> list[int]:
    """설정 `leading.periods`를 읽어 모양을 확인하고 돌려준다. 첫 값이 구성 종목을 받는 기간이다."""
    value: Any = settings.get(session, "leading.periods")
    valid = isinstance(value, list) and value and len(set(value)) == len(value)
    if not valid or any(type(days) is not int or days < 1 for days in value):
        raise ValueError(
            f"설정 leading.periods는 겹치지 않는 1 이상의 정수 목록이어야 합니다: {value!r}"
        )
    return value


def _index_dates(session: Session, market: Market) -> list[dt.date]:
    """그 시장 기준 지수(`leading.benchmark`)의 일봉 날짜. 오름차순이다."""
    benchmark: dict[str, str] = settings.get(session, "leading.benchmark")
    code = benchmark.get(market)
    if code is None:
        return []
    return list(
        session.scalars(
            select(models.PriceDaily.date)
            .join(models.Symbol, models.Symbol.id == models.PriceDaily.symbol_id)
            .where(
                models.Symbol.market == market,
                models.Symbol.code == code,
                models.Symbol.kind == SymbolKind.INDEX,
            )
            .order_by(models.PriceDaily.date)
        )
    )


def _is_intraday(now: dt.datetime) -> bool:
    """한국시간 평일 08:00~16:00인지. 이때 받은 값은 전 거래일 날짜로 저장되므로 받지 않는다."""
    local = now.astimezone(KST)
    return local.weekday() < 5 and INTRADAY_START_HOUR <= local.hour < INTRADAY_END_HOUR


def _expected_day(now: dt.datetime) -> dt.date:
    """지금 받는 테마 값의 거래일. 한국시간 16시에 날이 바뀌고, 주말이면 앞선 금요일이다."""
    day = (now.astimezone(KST) - dt.timedelta(hours=INTRADAY_END_HOUR)).date()
    while day.weekday() >= 5:
        day -= dt.timedelta(days=1)
    return day


# ---- 테마 ----


def _collect_themes(
    context: JobContext, market: Market, now: dt.datetime, periods: list[int], day: dt.date
) -> JobResult:
    """테마 목록을 맞추고 테마마다 값을 받아 `day` 날짜로 저장한다. 테마 하나 단위로 커밋한다.

    `day`(지수의 마지막 일봉 날짜)가 지금 받는 값의 거래일이 아니면 받지 않고 `notes`에 적는다.
    꺼진 테마도 받는다(과거 값을 다시 받을 수 없다). 한 테마가 실패해도 나머지는 계속한다. 다만
    인증 오류나 호출 한도 초과면 남은 테마는 부르지 않고 `KR:theme:남은 N개`로만 남긴다.
    """
    if market != Market.KR:
        return JobResult()
    with context.session_factory() as session:
        adapters = routing.route(session, DataKind.SECTORS, market, SymbolKind.STOCK)
    if not adapters:
        # 키가 없는 어댑터는 미설정으로 두고 건너뛴다(코딩 규칙 5절). 실패로 치지 않는다
        logger.info("테마 %s 건너뜀: 설정된 어댑터가 없습니다", market)
        return JobResult()
    if _is_intraday(now):
        logger.info("테마 %s 건너뜀: 장중입니다", market)
        return JobResult()
    expected = _expected_day(now)
    if day != expected:
        # 지수 일봉이 오늘 치가 아니면 오늘 값이 지난 날짜로 저장된다. 휴장일에는 정상이다
        note = f"{THEME_SKIP_PREFIX}{market} (지수 일봉 {day:%y/%m/%d}, 기대 {expected:%y/%m/%d})"
        logger.info("%s", note)
        return JobResult(notes=(note,))
    # 그룹 코드가 제공자의 것이라 다른 어댑터로 넘어가지 않는다. 섹터 연결 설정에 적힌 어댑터는
    # 섹터 기능을 구현한다
    adapter = adapters[0]
    source = cast(SectorSource, adapter)
    list_target = f"{market}:{SectorGroupKind.THEME}"
    try:
        refs = source.sector_groups(SectorGroupKind.THEME)
    except AdapterError as exc:
        logger.warning("테마 목록 %s 실패: %s", market, exc)
        return _failed(list_target, adapter.name, exc)
    if not refs:
        logger.warning("테마 목록 %s 실패: 목록이 비었습니다", market)
        return JobResult(failed_targets=(list_target,), adapters=(adapter.name,))
    with context.session_factory() as session:
        targets, unsaved = _sync_themes(session, market, refs)
    results = [
        JobResult(
            failed_targets=tuple(f"{list_target}:{code}" for code in unsaved),
            adapters=(adapter.name,),
        )
    ]
    for index, (group_id, code) in enumerate(targets):
        with context.session_factory() as session:
            result, blocked = _collect_theme(
                session, source, adapter.name, market, group_id, code, periods, day
            )
        results.append(result)
        remaining = len(targets) - index - 1
        if blocked and remaining:
            logger.warning("테마 %s: 인증 오류나 한도 초과로 남은 %d개를 건너뜀", market, remaining)
            results.append(JobResult(failed_targets=(f"{list_target}:남은 {remaining}개",)))
        if blocked:
            break
    return merge_results(*results)


def _failed(target: str, adapter_name: str, error: AdapterError) -> JobResult:
    """어댑터 오류로 실패한 대상 하나의 결과."""
    return JobResult(
        failed_targets=(target,),
        adapters=(adapter_name,),
        error_kind=error.kind,
        raw_response=error.raw_response if isinstance(error, FormatChangedError) else None,
        format_changes=format_changes_from(error),
    )


def _sync_themes(
    session: Session, market: Market, refs: list[domain.SectorGroupRef]
) -> tuple[list[tuple[int, str]], list[str]]:
    """받은 테마 목록을 `sector_group`에 맞추고 커밋한다. 그룹은 `source_code`로 잇는다.

    새 테마는 켠 채로 넣고, 이름이 바뀌었으면 고친다. 목록에서 사라진 그룹은 건드리지 않는다. 다만
    새 코드의 이름이 사라진 그룹의 이름과 같으면 코드만 바뀐 것으로 보고 그 그룹의 코드를 고친다.
    값을 받을 테마의 `(그룹 id, 코드)`를 받은 순서대로, 그리고 이름이 다른 그룹과 겹쳐 저장하지
    못한 테마의 코드를 돌려준다. 이름만 못 고친 기존 테마는 값을 계속 받는다(과거 값을 다시 받을
    수 없다).
    """
    stored: dict[str, models.SectorGroup] = {}
    by_name: dict[str, models.SectorGroup] = {}
    for group in session.scalars(
        select(models.SectorGroup)
        .where(
            models.SectorGroup.market == market,
            models.SectorGroup.kind == SectorGroupKind.THEME,
            models.SectorGroup.source_code.is_not(None),
        )
        .order_by(models.SectorGroup.id)
    ):
        # `source_code`에 유일 제약이 없다. 겹치면 먼저 만든 그룹을 쓴다
        stored.setdefault(cast(str, group.source_code), group)
        by_name[group.name] = group
    listed = {ref.code for ref in refs}
    targets: dict[str, int] = {}
    unsaved: list[str] = []
    for ref in refs:
        if ref.code in targets or ref.code in unsaved:
            continue
        group = stored.get(ref.code)
        same = by_name.get(ref.name)
        if group is None and same is not None and same.source_code not in listed:
            # 코드만 바뀐 테마다. 같은 이름의 그룹이 쓰던 코드가 목록에서 사라졌으니 그 그룹을 쓴다
            logger.info(
                "테마 %s:%s: 이름이 같은 그룹(%s)의 코드를 바꿔 잇습니다",
                market,
                ref.code,
                same.source_code,
            )
            same.source_code = ref.code
            group = same
        if group is not None and group.name == ref.name:
            targets[ref.code] = group.id
            continue
        group_id = None if group is None else group.id
        try:
            # 이름의 유일 제약에 걸리면 이 테마만 되돌린다
            with session.begin_nested():
                if group is None:
                    group = models.SectorGroup(
                        market=market,
                        kind=SectorGroupKind.THEME,
                        name=ref.name,
                        source_code=ref.code,
                        is_active=True,
                    )
                    session.add(group)
                else:
                    group.name = ref.name
                session.flush()
                group_id = group.id
        except IntegrityError:
            logger.warning(
                "테마 %s:%s 실패: 이름 %s이(가) 다른 그룹과 겹칩니다", market, ref.code, ref.name
            )
            unsaved.append(ref.code)
        if group_id is not None:
            targets[ref.code] = group_id
    session.commit()
    return [(group_id, code) for code, group_id in targets.items()], unsaved


def _collect_theme(
    session: Session,
    source: SectorSource,
    adapter_name: str,
    market: Market,
    group_id: int,
    code: str,
    periods: list[int],
    day: dt.date,
) -> tuple[JobResult, bool]:
    """테마 하나를 받아 저장하고 커밋한다. 실패하면 되돌리고 실패 대상으로 돌려준다.

    첫 기간은 구성 종목까지(전 쪽), 나머지 기간은 수익률만(1쪽) 받는다. 첫 기간의 값이 빈 테마는
    아무것도 저장하지 않고 나머지 기간도 부르지 않는다(실패가 아니다).
    둘째 값은 그 실패가 같은 어댑터를 더 불러도 소용없는 것(`blocks_adapter`)인지다.
    """
    target = f"{market}:{SectorGroupKind.THEME}:{code}"
    try:
        first = source.sector_snapshot(code, periods[0], members=True)
        if first is None:
            logger.info("테마 %s 건너뜀: 값이 비었습니다", target)
            return JobResult(adapters=(adapter_name,)), False
        returns = {periods[0]: first.return_pct}
        for days in periods[1:]:
            snapshot = source.sector_snapshot(code, days, members=False)
            if snapshot is None:
                logger.warning("테마 %s: %d일 수익률이 비어 저장하지 않습니다", target, days)
            else:
                returns[days] = snapshot.return_pct
    except AdapterError as exc:
        logger.warning("테마 %s 실패: %s", target, exc)
        return _failed(target, adapter_name, exc), blocks_adapter(exc)
    try:
        _store_theme(session, market, group_id, day, first, returns)
        session.commit()
    except IntegrityError as exc:
        # 받는 사이에 다른 곳(관리 화면)에서 같은 종목을 등록한 경우다. 다음 실행에서 다시 받는다
        session.rollback()
        logger.warning("테마 %s 실패: 저장하지 못했습니다(%s)", target, exc.orig)
        return JobResult(failed_targets=(target,), adapters=(adapter_name,)), False
    return JobResult(row_count=1, adapters=(adapter_name,)), False


def _store_theme(
    session: Session,
    market: Market,
    group_id: int,
    day: dt.date,
    snapshot: domain.SectorSnapshot,
    returns: dict[int, float],
) -> None:
    """테마 하나의 일간 값, 기간 수익률, 구성 종목을 저장한다. 커밋하지 않는다."""
    # 같은 코드는 먼저 온 것만 남긴다
    members: dict[str, domain.SectorMember] = {}
    for member in snapshot.members:
        members.setdefault(member.code, member)
    trade_values = [m.trade_value for m in members.values() if m.trade_value is not None]
    session.merge(
        models.SectorDaily(
            group_id=group_id,
            date=day,
            change_pct=snapshot.change_pct,
            trade_value=sum(trade_values) if trade_values else None,
            member_count=len(members),
        )
    )
    for days, return_pct in returns.items():
        session.merge(
            models.SectorReturn(group_id=group_id, date=day, days=days, return_pct=return_pct)
        )
    symbol_ids = _ensure_symbols(session, market, list(members.values()))
    rows = {
        row.symbol_id: row
        for row in session.scalars(
            select(models.SectorMember).where(models.SectorMember.group_id == group_id)
        )
    }
    for code, member in members.items():
        symbol_id = symbol_ids[code]
        row = rows.pop(symbol_id, None)
        if row is None:
            row = models.SectorMember(group_id=group_id, symbol_id=symbol_id)
            session.add(row)
        row.return_pct = member.return_pct
        row.trade_value = member.trade_value
    for row in rows.values():  # 구성에서 빠진 종목
        session.delete(row)


def _ensure_symbols(
    session: Session, market: Market, members: list[domain.SectorMember]
) -> dict[str, int]:
    """구성 종목의 `symbol.id`를 코드별로 돌려준다. 종목을 하나씩 조회하지 않고 묶어서 찾는다.

    없는 종목은 관심종목이 아닌 주식으로 넣는다. 있는 종목은 관심종목이 아닐 때만 이름을 고친다
    (관심종목의 이름은 사용자가 정한 것이다).
    """
    symbols: dict[str, models.Symbol] = {}
    codes = [member.code for member in members]
    for start in range(0, len(codes), CHUNK):
        found = session.scalars(
            select(models.Symbol).where(
                models.Symbol.market == market,
                models.Symbol.code.in_(codes[start : start + CHUNK]),
            )
        )
        symbols.update((symbol.code, symbol) for symbol in found)
    for member in members:
        symbol = symbols.get(member.code)
        if symbol is None:
            symbol = models.Symbol(
                market=market,
                code=member.code,
                name=member.name or member.code,
                kind=SymbolKind.STOCK,
                currency=THEME_CURRENCY,
                is_watch=False,
            )
            session.add(symbol)
            symbols[member.code] = symbol
        elif not symbol.is_watch and member.name and symbol.name != member.name:
            symbol.name = member.name
    session.flush()  # 새 종목의 id를 한 번에 받는다
    return {code: symbol.id for code, symbol in symbols.items()}


# ---- 그룹 값 계산 ----


def _compute_groups(
    context: JobContext, market: Market, periods: list[int], index_dates: list[dt.date]
) -> JobResult:
    """켜진 `etf`·`custom` 그룹의 값을 일봉으로 계산해 저장한다. 어댑터를 부르지 않는다.

    그룹마다 마지막 저장 날짜부터(그날 포함. 처음이면 처음부터) 지수 일봉이 있는 날짜를 다시
    계산해 덮어쓰고 커밋한다. 일봉은 한 번만 읽는다. 건수는 값을 저장한 날짜 수다.
    """
    active = (
        models.SectorGroup.market == market,
        models.SectorGroup.kind.in_([SectorGroupKind.ETF, SectorGroupKind.CUSTOM]),
        models.SectorGroup.is_active,
    )
    with context.session_factory() as session:
        groups = session.execute(
            select(models.SectorGroup.id, models.SectorGroup.kind, models.SectorGroup.etf_symbol_id)
            .where(*active)
            .order_by(models.SectorGroup.id)
        ).all()
        if not groups:
            return JobResult()
        group_ids = select(models.SectorGroup.id).where(*active)
        members: dict[int, list[int]] = defaultdict(list)
        for group_id, symbol_id in session.execute(
            select(models.SectorMember.group_id, models.SectorMember.symbol_id)
            .where(models.SectorMember.group_id.in_(group_ids))
            .order_by(models.SectorMember.group_id, models.SectorMember.symbol_id)
        ):
            members[group_id].append(symbol_id)
        last_dates: dict[int, dt.date] = {
            group_id: last
            for group_id, last in session.execute(
                select(models.SectorDaily.group_id, func.max(models.SectorDaily.date))
                .where(models.SectorDaily.group_id.in_(group_ids))
                .group_by(models.SectorDaily.group_id)
            )
        }
        etf_ids = {etf_id for _, _, etf_id in groups if etf_id is not None}
        member_ids = {symbol_id for ids in members.values() for symbol_id in ids}
        series = _read_series(session, sorted(etf_ids | member_ids))
    row_count = 0
    for group_id, kind, etf_symbol_id in groups:
        member_series = [series[sid] for sid in members[group_id] if sid in series]
        if kind == SectorGroupKind.ETF:
            if etf_symbol_id not in series:
                logger.warning("섹터 그룹 %d 건너뜀: 대표 ETF의 일봉이 없습니다", group_id)
                continue
            sources = [series[etf_symbol_id]]
        else:
            sources = member_series
        last = last_dates.get(group_id)
        dates = index_dates if last is None else [day for day in index_dates if day >= last]
        daily: list[dict[str, Any]] = []
        returns: list[dict[str, Any]] = []
        for day in dates:
            # 그날 일봉과 전 거래일 종가가 있는 종목만 값에 든다
            changes = [(s, _return_at(s, day, 1)) for s in sources]
            included = [(s, change) for s, change in changes if change is not None]
            if not included:
                continue
            # 거래대금은 `etf`에서 구성 종목 전체, `custom`에서 평균에 든 종목의 합이다
            traded = member_series if kind == SectorGroupKind.ETF else [s for s, _ in included]
            trade_values = [
                value
                for s in traded
                if day in s.index and (value := s.trade_values[s.index[day]]) is not None
            ]
            daily.append(
                {
                    "group_id": group_id,
                    "date": day,
                    "change_pct": sum(change for _, change in included) / len(included),
                    "trade_value": sum(trade_values) if trade_values else None,
                    "member_count": len(members[group_id])
                    if kind == SectorGroupKind.ETF
                    else len(included),
                }
            )
            for days in periods:
                # 일봉이 모자란 종목은 평균에서 뺀다. 남는 종목이 없으면 그 기간은 저장하지 않는다
                values = [
                    value for s, _ in included if (value := _return_at(s, day, days)) is not None
                ]
                if values:
                    returns.append(
                        {
                            "group_id": group_id,
                            "date": day,
                            "days": days,
                            "return_pct": sum(values) / len(values),
                        }
                    )
        if dates:
            with context.session_factory() as session:
                _replace_values(session, group_id, dates[0], daily, returns)
                session.commit()
        row_count += len(daily)
    return JobResult(row_count=row_count)


def _read_series(session: Session, symbol_ids: Sequence[int]) -> dict[int, _Series]:
    """종목들의 일봉 전체를 읽는다. 일봉이 없는 종목은 결과에 없다."""
    series: dict[int, _Series] = {}
    for start in range(0, len(symbol_ids), CHUNK):
        rows = session.execute(
            select(
                models.PriceDaily.symbol_id,
                models.PriceDaily.date,
                models.PriceDaily.close,
                models.PriceDaily.trade_value,
            )
            .where(models.PriceDaily.symbol_id.in_(symbol_ids[start : start + CHUNK]))
            .order_by(models.PriceDaily.symbol_id, models.PriceDaily.date)
        )
        for symbol_id, day, close, trade_value in rows:
            item = series.get(symbol_id)
            if item is None:
                item = series[symbol_id] = _Series([], [], {})
            item.index[day] = len(item.closes)
            item.closes.append(close)
            item.trade_values.append(trade_value)
    return series


def _return_at(series: _Series, day: dt.date, days: int) -> float | None:
    """`day`의 종가가 그 종목의 `days`거래일 전 종가보다 몇 % 올랐는지.

    그날 일봉이 없거나 일봉이 모자라면 `None`이다.
    """
    position = series.index.get(day)
    if position is None:
        return None
    return trailing_return(series.closes[max(0, position - days) : position + 1], days)


def _replace_values(
    session: Session,
    group_id: int,
    start: dt.date,
    daily: list[dict[str, Any]],
    returns: list[dict[str, Any]],
) -> None:
    """그룹의 `start`부터의 값을 지우고 새로 계산한 값을 넣는다. 커밋하지 않는다.

    지우고 넣으므로 일봉이 바뀌어 더는 계산되지 않는 날짜의 값이 남지 않는다.
    """
    for model in (models.SectorReturn, models.SectorDaily):
        session.execute(delete(model).where(model.group_id == group_id, model.date >= start))
    if daily:
        session.execute(insert(models.SectorDaily), daily)
    if returns:
        session.execute(insert(models.SectorReturn), returns)
