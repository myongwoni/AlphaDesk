"""주도 섹터·주도주 판정. 규칙은 주도 섹터 명세(DG04) 1절~3절·6절, 저장은 DB 명세(DG02) 3.2절이다.

작업(`scheduler.py`)이 섹터 수집 뒤에 부른다. DB만 읽고 어댑터를 부르지 않는다.
판정 규칙은 DB를 읽은 뒤의 순수 함수(`judge_day`, `pick_stocks`)에 있다.
"""

import datetime as dt
import logging
from bisect import bisect_left, bisect_right
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.collectors import JobContext, JobResult, trailing_return
from alpha_desk.domain import LeadingStatus, Market, SectorGroupKind, SymbolKind
from alpha_desk.models import (
    LeadingSectorDaily,
    LeadingStockDaily,
    PriceDaily,
    SectorDaily,
    SectorGroup,
    SectorMember,
    SectorReturn,
    Symbol,
)

logger = logging.getLogger(__name__)

SKIP_PREFIX = "판정 안 함: "


@dataclass(frozen=True)
class Rules:
    """판정 기준. 설정의 `leading.*` 값이다."""

    periods: tuple[int, ...]
    top_n: int
    keep_rank: int
    min_members: int
    overlap_pct: float
    candidate_count: int
    stock_pool: int
    stocks_per_sector: int


@dataclass(frozen=True)
class GroupRow:
    """판정 날짜의 그룹 한 줄. 모든 기간의 수익률이 있는 켜진 그룹만 만든다."""

    group_id: int
    kind: str
    returns: tuple[float, ...]  # `Rules.periods` 순서의 기간 수익률(%)
    member_count: int | None = None  # 그 날짜의 구성 종목 수. 테마에만 쓴다


@dataclass(frozen=True)
class SectorResult:
    """`leading_sector_daily` 한 줄."""

    group_id: int
    rank: int | None
    score: float | None
    status: LeadingStatus
    streak_days: int


@dataclass(frozen=True)
class StockRow:
    """주도주를 고를 구성 종목 한 줄."""

    symbol_id: int
    return_pct: float  # 첫 기간(20일) 수익률(%)
    trade_value: int  # 당일 거래대금


@dataclass(frozen=True)
class StrongSector:
    """당일 강세 섹터 한 줄."""

    group_id: int
    name: str
    change_pct: float  # 일간 등락률(%)
    is_leading: bool  # 그 날짜의 주도 섹터(신규·유지)인지


# --- 판정 규칙(순수 함수) ---


def is_target(row: GroupRow, rules: Rules) -> bool:
    """판정 대상인지. 테마는 구성 종목이 `min_members`개 이상이어야 한다.

    모든 기간의 수익률이 있는 켜진 그룹이라는 조건은 `GroupRow`를 만들 때 이미 걸렀다.
    주도 섹터 판정과 당일 강세 섹터가 함께 쓴다.
    """
    return row.kind != SectorGroupKind.THEME or (row.member_count or 0) >= rules.min_members


def _scores(targets: Sequence[GroupRow]) -> dict[int, float]:
    """대상의 점수. 기간마다 수익률 순위를 0~100 백분위로 바꿔 평균한다.

    수익률이 같으면 같은 순위다. 대상이 하나면 백분위는 100이다.
    """
    count = len(targets)
    totals = dict.fromkeys((row.group_id for row in targets), 0.0)
    periods = len(targets[0].returns) if targets else 0
    for index in range(periods):
        values = sorted(row.returns[index] for row in targets)
        for row in targets:
            # 순위는 자기보다 수익률이 높은 그룹 수 + 1이다
            rank = count - bisect_right(values, row.returns[index]) + 1
            totals[row.group_id] += 100.0 if count == 1 else 100 * (count - rank) / (count - 1)
    return {group_id: total / periods for group_id, total in totals.items()}


def _overlaps(one: Collection[int], other: Collection[int], overlap_pct: float) -> bool:
    """두 그룹의 구성 종목이 겹치는지. 공통 종목 수 ÷ 작은 쪽 종목 수가 기준 이상이면 참이다.

    구성 종목이 없는 그룹은 겹치지 않는 것으로 본다.
    """
    smaller = min(len(one), len(other))
    if smaller == 0:
        return False
    return len(set(one) & set(other)) * 100 >= overlap_pct * smaller


def judge_day(
    rows: Sequence[GroupRow],
    index_returns: Sequence[float],
    members: Mapping[int, Collection[int]],
    previous: Mapping[int, int],
    rules: Rules,
) -> list[SectorResult]:
    """하루의 주도 섹터를 판정한다. 주도 섹터(순위순)에 이어 이탈한 그룹(id순)을 돌려준다.

    `index_returns`는 `rows`의 수익률과 같은 순서의 지수 기간 수익률, `members`는 그룹의 구성
    종목, `previous`는 전 거래일 주도 섹터의 연속 일수다(첫날은 비어 있다).
    """
    # 1. 대상
    targets = [row for row in rows if is_target(row, rules)]
    # 2. 점수. 동점은 첫 기간(20일) 수익률이 높은 쪽이 앞선다(그것도 같으면 id순)
    scores = _scores(targets)

    def order(row: GroupRow) -> tuple[float, float, int]:
        return (-scores[row.group_id], -row.returns[0], row.group_id)

    # 3. 자격: 모든 기간의 수익률이 0보다 크고 지수보다 높다
    qualified = sorted(
        (
            row
            for row in targets
            if all(
                value > 0 and value > index
                for value, index in zip(row.returns, index_returns, strict=True)
            )
        ),
        key=order,
    )
    candidates = qualified[: rules.candidate_count] + [
        row for row in qualified[rules.candidate_count :] if row.group_id in previous
    ]
    # 4. 겹침 제거: 전 거래일 주도 섹터를 먼저 보고(안정 정렬이라 점수순이 남는다), 이미 남긴
    # 그룹과 겹치면 뺀다. 순위는 남은 그룹의 점수순이다
    kept: list[GroupRow] = []
    for row in sorted(candidates, key=lambda row: row.group_id not in previous):
        mine = members.get(row.group_id, ())
        if not any(
            _overlaps(mine, members.get(other.group_id, ()), rules.overlap_pct) for other in kept
        ):
            kept.append(row)
    kept.sort(key=order)
    # 5·6. 선정과 상태
    results: list[SectorResult] = []
    for rank, row in enumerate(kept, start=1):
        streak = previous.get(row.group_id)
        if streak is not None and rank <= max(rules.top_n, rules.keep_rank):
            results.append(
                SectorResult(
                    row.group_id, rank, scores[row.group_id], LeadingStatus.KEEP, streak + 1
                )
            )
        elif streak is None and rank <= rules.top_n:
            results.append(
                SectorResult(row.group_id, rank, scores[row.group_id], LeadingStatus.NEW, 1)
            )
    selected = {result.group_id for result in results}
    results.extend(
        SectorResult(group_id, None, scores.get(group_id), LeadingStatus.EXIT, previous[group_id])
        for group_id in sorted(previous)
        if group_id not in selected
    )
    return results


def pick_stocks(stocks: Sequence[StockRow], rules: Rules) -> list[StockRow]:
    """한 섹터의 주도주를 순위순으로 돌려준다.

    수익률이 0보다 큰 종목의 수익률 상위 `stock_pool`개 가운데 거래대금 상위
    `stocks_per_sector`개다. 후보가 모자라면 있는 만큼만 고른다.
    """
    pool = sorted(
        (stock for stock in stocks if stock.return_pct > 0),
        key=lambda stock: (-stock.return_pct, stock.symbol_id),
    )[: rules.stock_pool]
    pool.sort(key=lambda stock: (-stock.trade_value, -stock.return_pct, stock.symbol_id))
    return pool[: rules.stocks_per_sector]


# --- DB 읽기 ---


def load_rules(session: Session) -> Rules:
    """설정에서 판정 기준을 읽는다."""
    return Rules(
        periods=tuple(settings.get(session, "leading.periods")),
        top_n=settings.get(session, "leading.top_n"),
        keep_rank=settings.get(session, "leading.keep_rank"),
        min_members=settings.get(session, "leading.min_members"),
        overlap_pct=settings.get(session, "leading.overlap_pct"),
        candidate_count=settings.get(session, "leading.candidate_count"),
        stock_pool=settings.get(session, "leading.stock_pool"),
        stocks_per_sector=settings.get(session, "leading.stocks_per_sector"),
    )


def _index_returns(
    session: Session, market: Market, periods: Sequence[int]
) -> tuple[list[dt.date], dict[dt.date, tuple[float, ...]]]:
    """기준 지수의 일봉 날짜(오름차순)와, 모든 기간의 수익률을 구할 수 있는 날짜의 수익률."""
    code = settings.get(session, "leading.benchmark").get(market)
    bars = session.execute(
        select(PriceDaily.date, PriceDaily.close)
        .join(Symbol, Symbol.id == PriceDaily.symbol_id)
        .where(Symbol.market == market, Symbol.code == code, Symbol.kind == SymbolKind.INDEX)
        .order_by(PriceDaily.date)
    ).all()
    dates = [date for date, _ in bars]
    closes = [close for _, close in bars]
    longest = max(periods)
    returns: dict[dt.date, tuple[float, ...]] = {}
    for position in range(longest, len(bars)):
        window = closes[position - longest : position + 1]
        values = [trailing_return(window, days) for days in periods]
        if all(value is not None for value in values):
            returns[dates[position]] = tuple(value for value in values if value is not None)
    return dates, returns


def _complete_counts(
    session: Session, group_ids: Collection[int], periods: Sequence[int]
) -> dict[dt.date, int]:
    """날짜별로, 모든 기간의 수익률이 있는 그룹의 수."""
    complete = (
        select(SectorReturn.date)
        .where(SectorReturn.group_id.in_(group_ids), SectorReturn.days.in_(periods))
        .group_by(SectorReturn.date, SectorReturn.group_id)
        .having(func.count() == len(set(periods)))
        .subquery()
    )
    rows = session.execute(select(complete.c.date, func.count()).group_by(complete.c.date))
    return {date: count for date, count in rows}


def _group_rows(
    session: Session, kinds: Mapping[int, str], rules: Rules, days: Sequence[dt.date]
) -> dict[dt.date, list[GroupRow]]:
    """판정할 날짜들의 그룹 줄. 모든 기간의 수익률이 있는 그룹만 담는다(id순)."""
    if not days:
        return {}
    span = (min(days), max(days))
    returns: dict[tuple[dt.date, int], dict[int, float]] = {}
    for date, group_id, period, value in session.execute(
        select(SectorReturn.date, SectorReturn.group_id, SectorReturn.days, SectorReturn.return_pct)
        .where(
            SectorReturn.group_id.in_(list(kinds)),
            SectorReturn.days.in_(rules.periods),
            SectorReturn.date.between(*span),
        )
        .order_by(SectorReturn.date, SectorReturn.group_id)
    ):
        returns.setdefault((date, group_id), {})[period] = value
    themes = [group_id for group_id, kind in kinds.items() if kind == SectorGroupKind.THEME]
    counts = {
        (date, group_id): count
        for date, group_id, count in session.execute(
            select(SectorDaily.date, SectorDaily.group_id, SectorDaily.member_count).where(
                SectorDaily.group_id.in_(themes), SectorDaily.date.between(*span)
            )
        )
    }
    rows: dict[dt.date, list[GroupRow]] = {}
    for (date, group_id), by_period in returns.items():
        if all(period in by_period for period in rules.periods):
            rows.setdefault(date, []).append(
                GroupRow(
                    group_id,
                    kinds[group_id],
                    tuple(by_period[period] for period in rules.periods),
                    counts.get((date, group_id)),
                )
            )
    return rows


def strong_sectors(session: Session, market: Market, day: dt.date) -> list[StrongSector]:
    """그 날짜의 당일 강세 섹터. 판정 대상 가운데 오른 그룹의 일간 등락률 상위 `strong.top_n`개다.

    등락률이 같으면 id순이다. 그 날짜의 일간 값이 없는 그룹과 오르지 않은(등락률 0 이하) 그룹은
    빠지고, 남는 것이 없으면 빈 목록이다.
    """
    rules = load_rules(session)
    groups = {
        group.id: group
        for group in session.scalars(
            select(SectorGroup).where(SectorGroup.market == market, SectorGroup.is_active)
        )
    }
    kinds = {group_id: group.kind for group_id, group in groups.items()}
    targets = [
        row.group_id
        for row in _group_rows(session, kinds, rules, [day]).get(day, [])
        if is_target(row, rules)
    ]
    changes = session.execute(
        select(SectorDaily.group_id, SectorDaily.change_pct).where(
            SectorDaily.group_id.in_(targets), SectorDaily.date == day, SectorDaily.change_pct > 0
        )
    ).all()
    leaders = set(
        session.scalars(
            select(LeadingSectorDaily.group_id).where(
                LeadingSectorDaily.market == market,
                LeadingSectorDaily.date == day,
                LeadingSectorDaily.status != LeadingStatus.EXIT,
            )
        )
    )
    top = sorted(changes, key=lambda row: (-row.change_pct, row.group_id))
    return [
        StrongSector(group_id, groups[group_id].name, change_pct, group_id in leaders)
        for group_id, change_pct in top[: settings.get(session, "strong.top_n")]
    ]


class _Bars:
    """구성 종목의 일봉. 주도주를 고를 때 필요한 종목만 그때 읽어 둔다."""

    def __init__(self, session: Session) -> None:
        self._session = session
        # 종목별 (날짜, 종가, 거래대금). 날짜 오름차순이다
        self._bars: dict[int, tuple[list[dt.date], list[float], list[int]]] = {}

    def _load(self, symbol_ids: Collection[int]) -> None:
        missing = [symbol_id for symbol_id in symbol_ids if symbol_id not in self._bars]
        if not missing:
            return
        for symbol_id in missing:
            self._bars[symbol_id] = ([], [], [])
        for symbol_id, date, close, volume, trade_value in self._session.execute(
            select(
                PriceDaily.symbol_id,
                PriceDaily.date,
                PriceDaily.close,
                PriceDaily.volume,
                PriceDaily.trade_value,
            )
            .where(PriceDaily.symbol_id.in_(missing))
            .order_by(PriceDaily.symbol_id, PriceDaily.date)
        ):
            dates, closes, values = self._bars[symbol_id]
            dates.append(date)
            closes.append(close)
            # 거래대금이 없으면(미국) 종가 × 거래량이다
            values.append(trade_value if trade_value is not None else round(close * volume))

    def stocks(self, symbol_ids: Collection[int], day: dt.date, period: int) -> list[StockRow]:
        """그 날짜의 일봉이 있고 기간 수익률을 구할 수 있는 종목의 줄."""
        self._load(symbol_ids)
        rows: list[StockRow] = []
        for symbol_id in symbol_ids:
            dates, closes, values = self._bars[symbol_id]
            position = bisect_left(dates, day)
            if position == len(dates) or dates[position] != day:
                continue
            value = trailing_return(closes[max(0, position - period) : position + 1], period)
            if value is not None:
                rows.append(StockRow(symbol_id, value, values[position]))
        return rows


# --- 작업 ---


def _skip_note(
    market: Market,
    dates: Sequence[dt.date],
    index_returns: Mapping[dt.date, tuple[float, ...]],
    counts: Mapping[dt.date, int],
    active: int,
) -> str:
    """마지막 날짜를 판정하지 않는 까닭. 수집 이력에 덧붙인다."""
    if not dates:
        return f"{SKIP_PREFIX}{market} (지수 일봉 없음)"
    last = dates[-1]
    if last not in index_returns:
        return f"{SKIP_PREFIX}{market} {last:%y/%m/%d} (지수 일봉 부족)"
    return f"{SKIP_PREFIX}{market} {last:%y/%m/%d} (값 있는 그룹 {counts.get(last, 0)}/{active})"


def judge(context: JobContext, market: Market, start: dt.date | None = None) -> JobResult:
    """그 시장의 주도 섹터와 주도주를 판정해 저장한다. 건수는 쓴 `leading_sector_daily` 행이다.

    `start`부터(없으면 판정 결과가 있는 마지막 날짜의 다음 판정 가능한 날부터, 결과가 없으면
    처음부터) 기준 지수의 마지막 일봉 날짜까지의 판정 가능한 날을 오름차순으로 판정하고, 그
    범위의 결과를 지우고 다시 쓴다. `start`가 없고 마지막 판정일 뒤에 판정할 날이 없으면 그날만
    다시 쓴다. 재계산은 `start`를 앞당겨 부른다. 마지막 날짜가 판정 가능한 날이 아니면 그 까닭을
    `notes`에 적는다(실패가 아니다).
    """
    with context.session_factory() as session:
        rules = load_rules(session)
        kinds: dict[int, str] = dict(
            session.execute(
                select(SectorGroup.id, SectorGroup.kind)
                .where(SectorGroup.market == market, SectorGroup.is_active)
                .order_by(SectorGroup.id)
            ).all()
        )
        dates, index_returns = _index_returns(session, market, rules.periods)
        group_ids = list(kinds)
        counts = _complete_counts(session, group_ids, rules.periods)
        # 판정 가능한 날: 지수 수익률이 있고, 값이 있는 켜진 그룹이 켜진 그룹의 절반 이상이다
        judgeable = [
            day
            for day in dates
            if day in index_returns and 0 < len(kinds) <= counts.get(day, 0) * 2
        ]
        notes: tuple[str, ...] = ()
        if not dates or dates[-1] not in judgeable:
            notes = (_skip_note(market, dates, index_returns, counts, len(kinds)),)
            logger.info("주도 섹터: %s", notes[0])

        first = start
        if first is None:
            # 저장된 마지막 판정일은 소급해 바꾸지 않는다(구성 종목은 현재 값뿐이다). 그 뒤에 판정할
            # 날이 있으면 거기서부터 하고, 없으면(같은 날 재실행) 그날만 다시 쓴다
            last = session.scalar(
                select(func.max(LeadingSectorDaily.date)).where(LeadingSectorDaily.market == market)
            )
            first = next((day for day in judgeable if last is not None and day > last), last)
        days = [day for day in judgeable if first is None or day >= first]
        earlier = [day for day in judgeable if first is not None and day < first]
        # 전 거래일 주도 섹터의 연속 일수. 날짜를 넘어가며 이어 쓴다
        previous: dict[int, int] = {}
        if earlier:
            previous = dict(
                session.execute(
                    select(LeadingSectorDaily.group_id, LeadingSectorDaily.streak_days).where(
                        LeadingSectorDaily.market == market,
                        LeadingSectorDaily.date == earlier[-1],
                        LeadingSectorDaily.status != LeadingStatus.EXIT,
                    )
                ).all()
            )

        # 범위의 결과를 지운다. 판정하는 날짜의 주도주는 날짜마다 지운다(테마의 주도주를 남긴다)
        in_range = [] if first is None else [LeadingSectorDaily.date >= first]
        session.execute(
            delete(LeadingSectorDaily).where(LeadingSectorDaily.market == market, *in_range)
        )
        stock_range = [] if first is None else [LeadingStockDaily.date >= first]
        session.execute(
            delete(LeadingStockDaily).where(
                LeadingStockDaily.market == market,
                LeadingStockDaily.date.notin_(days),
                *stock_range,
            )
        )

        group_rows = _group_rows(session, kinds, rules, days)
        # 구성 종목은 현재 값만 있다. 겹침 판단과 테마의 주도주에 쓴다
        members: dict[int, dict[int, SectorMember]] = {}
        for member in session.scalars(
            select(SectorMember).where(SectorMember.group_id.in_(group_ids))
        ):
            members.setdefault(member.group_id, {})[member.symbol_id] = member
        # 테마의 종목별 값은 마지막 수집 값이라, 그 그룹의 마지막 수집 날짜에만 주도주를 고른다
        collected: dict[int, dt.date] = dict(
            session.execute(
                select(SectorDaily.group_id, func.max(SectorDaily.date))
                .where(SectorDaily.group_id.in_(group_ids))
                .group_by(SectorDaily.group_id)
            ).all()
        )
        bars = _Bars(session)

        row_count = 0
        for day in days:
            results = judge_day(
                group_rows.get(day, []), index_returns[day], members, previous, rules
            )
            if results:
                session.execute(
                    insert(LeadingSectorDaily),
                    [
                        {
                            "market": market,
                            "date": day,
                            "group_id": result.group_id,
                            "rank": result.rank,
                            "score": result.score,
                            "status": result.status,
                            "streak_days": result.streak_days,
                        }
                        for result in results
                    ],
                )
            row_count += len(results)
            previous = {
                result.group_id: result.streak_days
                for result in results
                if result.status != LeadingStatus.EXIT
            }

            # 주도주. 마지막 수집 날짜가 아닌 테마는 있던 행을 그대로 둔다
            is_theme = {group_id: kinds[group_id] == SectorGroupKind.THEME for group_id in previous}
            untouched = [
                group_id
                for group_id in previous
                if is_theme[group_id] and collected.get(group_id) != day
            ]
            session.execute(
                delete(LeadingStockDaily).where(
                    LeadingStockDaily.market == market,
                    LeadingStockDaily.date == day,
                    LeadingStockDaily.group_id.notin_(untouched),
                )
            )
            stock_rows: list[dict[str, object]] = []
            for group_id in previous:
                if group_id in untouched:
                    continue
                group_members = members.get(group_id, {})
                if is_theme[group_id]:
                    stocks = [
                        StockRow(member.symbol_id, member.return_pct, member.trade_value)
                        for member in group_members.values()
                        if member.return_pct is not None and member.trade_value is not None
                    ]
                else:
                    stocks = bars.stocks(group_members.keys(), day, rules.periods[0])
                stock_rows.extend(
                    {
                        "market": market,
                        "date": day,
                        "group_id": group_id,
                        "symbol_id": stock.symbol_id,
                        "rank": rank,
                        "return_pct": stock.return_pct,
                        "trade_value": stock.trade_value,
                    }
                    for rank, stock in enumerate(pick_stocks(stocks, rules), start=1)
                )
            if stock_rows:
                session.execute(insert(LeadingStockDaily), stock_rows)
        session.commit()
    return JobResult(row_count=row_count, notes=notes)
