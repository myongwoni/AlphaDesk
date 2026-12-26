"""화면과 메시지가 함께 쓰는 조회 함수."""

import datetime as dt
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from alpha_desk.domain import LoadStatus, Market, RunStatus, SymbolKind
from alpha_desk.models import CollectRun, InvestorFlowDaily, PriceDaily, Symbol

# 시장별 수집 작업의 이름. 작업 표(`scheduler.JOBS`)의 이름과 같다
COLLECT_JOBS = {Market.KR: "collect_kr", Market.US: "collect_us"}
FAILED_TARGETS_PREFIX = "실패한 대상: "
# 거래량 배수의 분모로 쓰는 거래일 수. 최신 봉은 평균에 넣지 않는다
VOLUME_AVERAGE_DAYS = 20
# 기간 수익률의 거래일 수. 최신 종가를 이만큼 앞선 거래일의 종가와 견준다
RETURN_DAYS = 20
# 종목 상세의 수급 추이에 쓰는 거래일 수
FLOW_DAYS = 60


@dataclass(frozen=True)
class LoadState:
    """종목 하나의 일봉 적재 상태. 마지막 날짜는 일봉이 있을 때만 있다."""

    status: LoadStatus
    last_date: dt.date | None = None


@dataclass(frozen=True)
class Quote:
    """종목 하나의 최신 시세 요약. 계산할 데이터가 모자란 값은 `None`이다."""

    symbol: Symbol
    date: dt.date | None = None  # 최신 일봉의 날짜
    close: float | None = None
    volume: int | None = None  # 최신 봉의 거래량
    change: float | None = None  # 최신 종가 − 직전 봉 종가
    change_pct: float | None = None  # 직전 봉 종가 대비 등락률(%)
    volume_ratio: float | None = None  # 최신 거래량 ÷ 그 이전 20거래일 평균
    return_20d: float | None = None  # 20거래일 전 종가 대비 수익률(%)
    foreign_net: int | None = None  # 최신 일봉과 같은 날짜의 순매수(원)
    institution_net: int | None = None


def watchlist(session: Session, market: Market) -> list[Symbol]:
    """켜져 있는 관심종목을 이름순으로 돌려준다."""
    return list(
        session.scalars(
            select(Symbol)
            .where(Symbol.market == market, Symbol.is_watch, Symbol.is_active)
            .order_by(Symbol.name)
        )
    )


def indices(session: Session, market: Market) -> list[Symbol]:
    """그 시장의 켜져 있는 지수. 초기 데이터에 넣은 순서다."""
    return list(
        session.scalars(
            select(Symbol)
            .where(Symbol.market == market, Symbol.kind == SymbolKind.INDEX, Symbol.is_active)
            .order_by(Symbol.id)
        )
    )


def find_symbol(session: Session, market: Market, code: str) -> Symbol | None:
    """시장과 코드로 종목 하나를 찾는다. 관심종목이 아니어도, 꺼져 있어도 돌려준다."""
    return session.scalars(
        select(Symbol).where(Symbol.market == market, Symbol.code == code)
    ).one_or_none()


def watch_symbols(session: Session) -> list[Symbol]:
    """관심종목 전체. 꺼진 것도 포함하며 시장, 이름순이다."""
    return list(
        session.scalars(select(Symbol).where(Symbol.is_watch).order_by(Symbol.market, Symbol.name))
    )


def last_runs(session: Session, jobs: Iterable[str]) -> dict[str, CollectRun]:
    """작업별 마지막 실행. 실행한 적이 없는 작업은 빠진다."""
    latest_ids = (
        select(func.max(CollectRun.id))
        .where(CollectRun.job.in_(list(jobs)))
        .group_by(CollectRun.job)
    )
    runs = session.scalars(select(CollectRun).where(CollectRun.id.in_(latest_ids)))
    return {run.job: run for run in runs}


def recent_runs(session: Session, limit: int = 100, failed_only: bool = False) -> list[CollectRun]:
    """수집 이력을 최근 것부터 돌려준다."""
    query = select(CollectRun).order_by(CollectRun.id.desc()).limit(limit)
    if failed_only:
        query = query.where(CollectRun.status == RunStatus.FAILED)
    return list(session.scalars(query))


def failed_job_count(session: Session, jobs: Iterable[str]) -> int:
    """마지막 실행이 실패인 작업의 수."""
    return sum(run.status == RunStatus.FAILED for run in last_runs(session, jobs).values())


def failed_targets(run: CollectRun | None) -> set[str]:
    """실패한 실행이 남긴 실패 대상(`시장:코드`). 작업 실행 틀이 적는 문구를 여기서만 해석한다."""
    if run is None or run.status != RunStatus.FAILED:
        return set()
    message = run.error_message or ""
    if not message.startswith(FAILED_TARGETS_PREFIX):
        return set()
    return {target.strip() for target in message.removeprefix(FAILED_TARGETS_PREFIX).split(",")}


def last_price_dates(session: Session, symbol_ids: Collection[int]) -> dict[int, dt.date]:
    """종목별 마지막 일봉 날짜. 일봉이 없는 종목은 빠진다."""
    rows = session.execute(
        select(PriceDaily.symbol_id, func.max(PriceDaily.date))
        .where(PriceDaily.symbol_id.in_(symbol_ids))
        .group_by(PriceDaily.symbol_id)
    )
    return {symbol_id: last_date for symbol_id, last_date in rows}


def load_states(
    session: Session, symbols: Collection[Symbol], running: Collection[str]
) -> dict[int, LoadState]:
    """종목별 일봉 적재 상태. `running`은 지금 실행 중인 작업의 이름이다.

    일봉이 있으면 완료, 없고 그 시장의 수집 작업이 실행 중이면 적재 중,
    마지막 실행의 실패 대상에 있으면 실패, 그 밖은 대기다.
    """
    last_dates = last_price_dates(session, [symbol.id for symbol in symbols])
    runs = last_runs(session, COLLECT_JOBS.values())
    failed = {market: failed_targets(runs.get(job)) for market, job in COLLECT_JOBS.items()}
    states = {}
    for symbol in symbols:
        if symbol.id in last_dates:
            state = LoadState(LoadStatus.DONE, last_dates[symbol.id])
        elif COLLECT_JOBS[Market(symbol.market)] in running:
            state = LoadState(LoadStatus.LOADING)
        elif f"{symbol.market}:{symbol.code}" in failed[Market(symbol.market)]:
            state = LoadState(LoadStatus.FAILED)
        else:
            state = LoadState(LoadStatus.WAITING)
        states[symbol.id] = state
    return states


def recent_bars(
    session: Session, symbol_ids: Collection[int], limit: int
) -> dict[int, list[PriceDaily]]:
    """종목별 최근 일봉 `limit`개. 최신 봉이 맨 앞이며 일봉이 없는 종목은 빠진다."""
    rank = (
        func.row_number()
        .over(partition_by=PriceDaily.symbol_id, order_by=PriceDaily.date.desc())
        .label("rank")
    )
    ranked = (
        select(PriceDaily.symbol_id, PriceDaily.date, rank)
        .where(PriceDaily.symbol_id.in_(symbol_ids))
        .subquery()
    )
    rows = session.scalars(
        select(PriceDaily)
        .join(
            ranked,
            (PriceDaily.symbol_id == ranked.c.symbol_id) & (PriceDaily.date == ranked.c.date),
        )
        .where(ranked.c.rank <= limit)
        .order_by(PriceDaily.symbol_id, PriceDaily.date.desc())
    )
    bars: dict[int, list[PriceDaily]] = {}
    for bar in rows:
        bars.setdefault(bar.symbol_id, []).append(bar)
    return bars


def daily_bars(session: Session, symbol_id: int) -> list[PriceDaily]:
    """종목 하나의 저장된 일봉 전체. 날짜 오름차순이다."""
    return list(
        session.scalars(
            select(PriceDaily).where(PriceDaily.symbol_id == symbol_id).order_by(PriceDaily.date)
        )
    )


def recent_flows(
    session: Session, symbol_id: int, limit: int = FLOW_DAYS
) -> list[InvestorFlowDaily]:
    """종목 하나의 최근 수급 `limit`거래일. 날짜 오름차순이다."""
    rows = session.scalars(
        select(InvestorFlowDaily)
        .where(InvestorFlowDaily.symbol_id == symbol_id)
        .order_by(InvestorFlowDaily.date.desc())
        .limit(limit)
    )
    return list(rows)[::-1]


def last_flows(session: Session, symbol_ids: Collection[int]) -> dict[int, InvestorFlowDaily]:
    """종목별 최신 일봉과 같은 날짜의 수급 행. 그 날짜의 수급이 없는 종목은 빠진다.

    종가와 수급이 서로 다른 날의 값으로 한 줄에 놓이지 않게 한다.
    """
    latest = (
        select(PriceDaily.symbol_id, func.max(PriceDaily.date).label("date"))
        .where(PriceDaily.symbol_id.in_(symbol_ids))
        .group_by(PriceDaily.symbol_id)
        .subquery()
    )
    rows = session.scalars(
        select(InvestorFlowDaily).join(
            latest,
            (InvestorFlowDaily.symbol_id == latest.c.symbol_id)
            & (InvestorFlowDaily.date == latest.c.date),
        )
    )
    return {flow.symbol_id: flow for flow in rows}


def quotes(session: Session, symbols: Collection[Symbol]) -> list[Quote]:
    """종목별 최신 시세 요약. 받은 종목의 순서를 지킨다.

    종목마다 조회하지 않도록 일봉과 수급을 한 번씩만 가져와 여기서 계산한다.
    """
    symbol_ids = [symbol.id for symbol in symbols]
    bars = recent_bars(session, symbol_ids, max(VOLUME_AVERAGE_DAYS, RETURN_DAYS) + 1)
    flows = last_flows(session, symbol_ids)
    return [_quote(symbol, bars.get(symbol.id, []), flows.get(symbol.id)) for symbol in symbols]


def _quote(symbol: Symbol, bars: list[PriceDaily], flow: InvestorFlowDaily | None) -> Quote:
    """최신 봉이 맨 앞인 일봉으로 요약을 만든다."""
    if not bars:
        return Quote(symbol)
    latest, earlier = bars[0], bars[1:]
    change = latest.close - earlier[0].close if earlier else None
    change_pct = None
    if earlier and earlier[0].close:
        change_pct = (latest.close / earlier[0].close - 1) * 100
    volume_ratio = None
    volumes = [bar.volume for bar in earlier[:VOLUME_AVERAGE_DAYS]]
    average = sum(volumes) / VOLUME_AVERAGE_DAYS
    # 20거래일이 다 차지 않았거나 거래가 없었으면 배수를 내지 않는다
    if len(volumes) == VOLUME_AVERAGE_DAYS and average > 0:
        volume_ratio = latest.volume / average
    return_20d = None
    if len(bars) > RETURN_DAYS and bars[RETURN_DAYS].close:
        return_20d = (latest.close / bars[RETURN_DAYS].close - 1) * 100
    return Quote(
        symbol=symbol,
        date=latest.date,
        close=latest.close,
        volume=latest.volume,
        change=change,
        change_pct=change_pct,
        volume_ratio=volume_ratio,
        return_20d=return_20d,
        foreign_net=None if flow is None else flow.foreign_net,
        institution_net=None if flow is None else flow.institution_net,
    )
