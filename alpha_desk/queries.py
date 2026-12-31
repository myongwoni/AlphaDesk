"""화면과 메시지가 함께 쓰는 조회 함수."""

import datetime as dt
from bisect import bisect_left
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.domain import (
    Account,
    EventCategory,
    FiscalPeriod,
    Importance,
    LeadingStatus,
    LoadStatus,
    MacroDisplay,
    MacroFrequency,
    Market,
    RunStatus,
    SectorGroupKind,
    SymbolKind,
)
from alpha_desk.models import (
    AlertLog,
    CollectRun,
    Disclosure,
    Event,
    Financial,
    InvestorFlowDaily,
    LeadingSectorDaily,
    LeadingStockDaily,
    MacroSeries,
    MacroValue,
    MarketBriefing,
    News,
    NewsSummary,
    PriceDaily,
    SectorGroup,
    SectorMember,
    SectorReturn,
    Symbol,
)

# 시장별 수집 작업의 이름. 작업 표(`scheduler.JOBS`)의 이름과 같다
COLLECT_JOBS = {Market.KR: "collect_kr", Market.US: "collect_us"}
FAILED_TARGETS_PREFIX = "실패한 대상: "
# 일봉만 받은 수집(종목 등록 뒤)이 수집 이력에 남기는 한 줄. 섹터 수집과 판정을 하지 않은 실행이다
BARS_ONLY_NOTE = "일봉만 수집"
# 거래량 배수의 분모로 쓰는 거래일 수. 최신 봉은 평균에 넣지 않는다
VOLUME_AVERAGE_DAYS = 20
# 기간 수익률의 거래일 수. 최신 종가를 이만큼 앞선 거래일의 종가와 견준다
RETURN_DAYS = 20
# 종목 상세의 수급 추이에 쓰는 거래일 수
FLOW_DAYS = 60
# 종목 상세의 실적 표에 싣는 기간 수와 공시 목록의 건수
EARNINGS_PERIODS = 8
DISCLOSURE_LIMIT = 20
# 종목 상세의 뉴스 목록의 건수
NEWS_LIMIT = 20
# 대시보드의 최근 공시 구역에 싣는 건수
DASHBOARD_DISCLOSURE_LIMIT = 10
# 관리의 알림 화면에 싣는 발송 기록의 건수
ALERT_LOG_LIMIT = 50
# 투자 지표의 순이익 합에 쓰는 분기 수
TRAILING_QUARTERS = 4
# 연속한 네 분기의 첫 기말일과 마지막 기말일은 아홉 달쯤 떨어져 있다(273~276일).
# 이 범위를 벗어나면 빠진 분기가 있거나 결산월이 바뀐 것이어서 1년 치 합이 아니다
TRAILING_SPAN_DAYS = (240, 300)
# 가장 최근 분기의 기말일이 기준일에서 이보다 멀면 오래된 재무여서 투자 지표를 내지 않는다
STALE_FINANCIAL_DAYS = 200
# 주식 수는 이보다 오래되면 쓰지 않는다. 국내는 2·4분기에만 있어 여섯 달 전 값은 정상이다
STALE_SHARES_DAYS = 366
# 실적 표에 싣는 손익 항목
INCOME_ACCOUNTS = (Account.REVENUE, Account.OPERATING_INCOME, Account.NET_INCOME)
# 변화를 %p로 적는 단위(금리)
POINT_UNIT = "%"
# `yoy` 값을 내려고 시작일보다 더 앞에서부터 읽는 일수(전년 같은 달)
YOY_LOOKBACK_DAYS = 366
# 카드와 대시보드의 최신 값·변화에 읽는 기간(약 14개월). 월간 지표의 최근 두 값이 넉넉히 든다
MACRO_STAT_DAYS = 430
# 일별 지표에서 이벤트 날짜와 그 뒤 첫 값 사이에 허용하는 일수. 넘으면 그 이벤트의 값이 아니다
EVENT_VALUE_MAX_DAYS = 7


@dataclass(frozen=True)
class MacroPoint:
    """거시지표의 화면에 보이는 값 하나. `yoy` 지표는 전년 같은 달 대비 %다."""

    date: dt.date
    value: float


@dataclass(frozen=True)
class MacroStat:
    """거시지표의 값 하나와 그 직전 값 대비 변화. 값이 없으면 날짜와 값이 `None`이다.

    `change`는 `in_points`가 참이면 차이(%p), 거짓이면 등락률(%)이다. 직전 값이 없거나
    등락률을 낼 수 없으면(직전 값이 0 이하) `None`이다.
    """

    series: MacroSeries
    in_points: bool
    date: dt.date | None = None
    value: float | None = None
    change: float | None = None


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


@dataclass(frozen=True)
class Valuation:
    """투자 지표. 저장하지 않고 재무 값과 종가로 계산하며, 계산할 수 없는 값은 `None`이다."""

    per: float | None = None  # 배
    pbr: float | None = None  # 배
    roe: float | None = None  # %


@dataclass(frozen=True)
class EarningsRow:
    """실적 표의 한 줄. 분기(`Q1`~`Q4`)나 연간(`FY`)의 손익이며 없는 항목은 `None`이다."""

    fiscal_year: int
    fiscal_period: str
    period_end: dt.date
    revenue: int | None = None
    operating_income: int | None = None
    net_income: int | None = None


@dataclass(frozen=True)
class Earnings:
    """실적 표. 줄은 최근 것부터이고, 자료가 없으면 줄이 없고 통화도 없다."""

    rows: list[EarningsRow]
    currency: str | None = None
    annual: bool = False  # 분기 줄이 하나도 없어 연간 줄을 실은 경우


@dataclass(frozen=True)
class LeadingSector:
    """그 날짜의 주도 섹터 한 줄. 이탈한 그룹은 여기에 담지 않는다."""

    group_id: int
    name: str
    rank: int
    status: str  # `LeadingStatus`의 `new`·`keep`
    streak_days: int
    returns: dict[int, float]  # 기간(거래일)별 수익률(%). 그 날짜에 저장된 기간만 있다
    kind: str  # `SectorGroupKind`


@dataclass(frozen=True)
class LeadingStock:
    """그 날짜의 주도주 한 줄. `trade_value`는 `currency`의 금액이다(국장 원, 미장 달러)."""

    symbol_id: int
    name: str
    return_pct: float  # 20일 수익률(%)
    trade_value: int
    currency: str
    code: str


@dataclass(frozen=True)
class LeadingSpan:
    """한 그룹이 주도 섹터였던 구간 하나."""

    group_id: int
    name: str
    entered: dt.date  # 그 구간의 신규 진입일
    exited: dt.date | None  # 이탈한 날. 유지 중이면 없다
    days: int  # 유지 일수(판정한 날을 센다)


@dataclass(frozen=True)
class SectorMemberRow:
    """섹터 그룹의 구성 종목 한 줄. 값이 없는 종목은 `None`이다."""

    symbol: Symbol
    return_pct: float | None = None  # 20일 수익률(%)
    trade_value: int | None = None  # 거래대금. 종목 통화의 금액이다(국장 원, 미장 달러)
    rank: int | None = None  # 그 날짜의 주도주 순위


@dataclass(frozen=True)
class SectorGroupRow:
    """섹터 그룹과 그 요약."""

    group: SectorGroup
    member_count: int  # 현재 구성 종목 수
    etf_code: str | None  # 대표 ETF의 종목 코드
    is_leading: bool  # 그 시장의 마지막 판정일에 주도 섹터(신규·유지)인지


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


def recent_runs(
    session: Session, limit: int = 100, failed_only: bool = False, job: str | None = None
) -> list[CollectRun]:
    """수집 이력을 최근 것부터 돌려준다. `job`을 주면 그 작업의 이력만 본다."""
    query = select(CollectRun).order_by(CollectRun.id.desc()).limit(limit)
    if failed_only:
        query = query.where(CollectRun.status == RunStatus.FAILED)
    if job:
        query = query.where(CollectRun.job == job)
    return list(session.scalars(query))


def recent_alerts(session: Session, limit: int = ALERT_LOG_LIMIT) -> list[AlertLog]:
    """알림 발송 기록을 최근 것부터 돌려준다."""
    return list(
        session.scalars(
            select(AlertLog).order_by(AlertLog.sent_at.desc(), AlertLog.id.desc()).limit(limit)
        )
    )


def failed_job_count(session: Session, jobs: Iterable[str]) -> int:
    """마지막 실행이 실패인 작업의 수."""
    return sum(run.status == RunStatus.FAILED for run in last_runs(session, jobs).values())


def failed_targets(run: CollectRun | None) -> set[str]:
    """실패한 실행이 남긴 실패 대상(`시장:코드`). 작업 실행 틀이 적는 문구를 여기서만 해석한다.

    첫 줄만 읽는다. 다음 줄부터는 덧붙인 문구(알림 실패 등)다.
    """
    if run is None or run.status != RunStatus.FAILED:
        return set()
    message = (run.error_message or "").split("\n", 1)[0]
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
    session: Session, symbol_ids: Collection[int], limit: int, day: dt.date | None = None
) -> dict[int, list[PriceDaily]]:
    """종목별 최근 일봉 `limit`개. 최신 봉이 맨 앞이며 일봉이 없는 종목은 빠진다.

    `day`를 주면 그 날짜까지의 일봉만 본다.
    """
    rank = (
        func.row_number()
        .over(partition_by=PriceDaily.symbol_id, order_by=PriceDaily.date.desc())
        .label("rank")
    )
    until = [] if day is None else [PriceDaily.date <= day]
    ranked = (
        select(PriceDaily.symbol_id, PriceDaily.date, rank)
        .where(PriceDaily.symbol_id.in_(symbol_ids), *until)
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


def last_flows(
    session: Session, symbol_ids: Collection[int], day: dt.date | None = None
) -> dict[int, InvestorFlowDaily]:
    """종목별 최신 일봉과 같은 날짜의 수급 행. 그 날짜의 수급이 없는 종목은 빠진다.

    종가와 수급이 서로 다른 날의 값으로 한 줄에 놓이지 않게 한다. `day`를 주면 그 날짜까지의
    일봉 가운데 최신 것을 본다.
    """
    until = [] if day is None else [PriceDaily.date <= day]
    latest = (
        select(PriceDaily.symbol_id, func.max(PriceDaily.date).label("date"))
        .where(PriceDaily.symbol_id.in_(symbol_ids), *until)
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


def quotes(
    session: Session, symbols: Collection[Symbol], day: dt.date | None = None
) -> list[Quote]:
    """종목별 최신 시세 요약. 받은 종목의 순서를 지킨다.

    종목마다 조회하지 않도록 일봉과 수급을 한 번씩만 가져와 여기서 계산한다. `day`를 주면 그
    날짜까지의 일봉으로 만든다(지난 브리핑). 그 날짜의 일봉이 없는 종목은 앞선 봉의 요약이므로
    `Quote.date`로 가린다.
    """
    symbol_ids = [symbol.id for symbol in symbols]
    bars = recent_bars(session, symbol_ids, max(VOLUME_AVERAGE_DAYS, RETURN_DAYS) + 1, day)
    flows = last_flows(session, symbol_ids, day)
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


def valuation(session: Session, symbol: Symbol, close: float | None, as_of: dt.date) -> Valuation:
    """종목 하나의 PER, PBR, ROE. `close`는 최신 종가다(`Quote.close`).

    `as_of`는 기준일이다(최신 일봉의 날짜, 일봉이 없으면 현재 한국 날짜).
    순이익은 기말일이 가장 늦은 분기 네 개의 합, 자본과 주식 수는 기말일이 가장 늦은 값이다.
    네 분기가 다 없거나 연속하지 않으면, 재무의 통화가 종목의 통화와 다르면, 가장 최근 분기가
    기준일에서 `STALE_FINANCIAL_DAYS`보다 멀면 계산하지 않는다.
    """
    quarters = _latest_financials(session, symbol.id, Account.NET_INCOME, TRAILING_QUARTERS)
    equity = _latest_financials(session, symbol.id, Account.EQUITY, 1)
    shares = _latest_financials(session, symbol.id, Account.SHARES, 1)
    if len(quarters) < TRAILING_QUARTERS or not equity:
        return Valuation()
    if any(row.currency != symbol.currency for row in [*quarters, *equity, *shares]):
        return Valuation()
    low, high = TRAILING_SPAN_DAYS
    if not low <= (quarters[0].period_end - quarters[-1].period_end).days <= high:
        return Valuation()
    if abs((as_of - quarters[0].period_end).days) > STALE_FINANCIAL_DAYS:
        return Valuation()
    net_income = sum(row.value for row in quarters)
    # 자본은 순이익의 가장 최근 분기와 같은 기말일의 값만 쓴다. 다른 분기 것이면 PBR, ROE를 비운다
    book = equity[0].value if equity[0].period_end == quarters[0].period_end else None
    # 주식 수의 기말일은 자본과 달라도 된다(국내 1·3분기에는 주식 수가 없다)
    cap = None
    if close is not None and shares:
        fresh = (as_of - shares[0].period_end).days <= STALE_SHARES_DAYS
        cap = close * shares[0].value if fresh else None
    if cap is not None and cap <= 0:
        cap = None  # 종가나 주식 수가 0 이하이면 시가총액이 아니다
    return Valuation(
        per=cap / net_income if cap is not None and net_income > 0 else None,
        pbr=cap / book if cap is not None and book is not None and book > 0 else None,
        roe=net_income / book * 100 if book is not None and book > 0 else None,
    )


def _latest_financials(
    session: Session, symbol_id: int, account: Account, limit: int
) -> list[Financial]:
    """그 항목의 분기 값을 기말일이 늦은 것부터 `limit`개. 연간(`FY`) 행은 쓰지 않는다."""
    return list(
        session.scalars(
            select(Financial)
            .where(
                Financial.symbol_id == symbol_id,
                Financial.account == account,
                Financial.fiscal_period != FiscalPeriod.FY,
            )
            .order_by(Financial.period_end.desc(), Financial.fiscal_year.desc())
            .limit(limit)
        )
    )


def earnings(session: Session, symbol_id: int, limit: int = EARNINGS_PERIODS) -> Earnings:
    """종목 하나의 최근 실적 `limit`개 기간(매출, 영업이익, 순이익). 최근 것부터다.

    분기 행을 쓰고, 분기 행이 하나도 없을 때만 연간(`FY`) 행을 쓴다.
    단위는 가장 최근 행의 통화로 정하고, 통화가 그와 다른 행의 금액은 비운다.
    """
    rows = list(
        session.scalars(
            select(Financial).where(
                Financial.symbol_id == symbol_id, Financial.account.in_(INCOME_ACCOUNTS)
            )
        )
    )
    quarterly = [row for row in rows if row.fiscal_period != FiscalPeriod.FY]
    chosen = quarterly or rows
    if not chosen:
        return Earnings(rows=[])
    currency = max(chosen, key=lambda row: row.period_end).currency
    periods: dict[tuple[dt.date, int, str], dict[str, int]] = {}
    for row in chosen:
        key = (row.period_end, row.fiscal_year, row.fiscal_period)
        values = periods.setdefault(key, {})
        if row.currency == currency:
            values[row.account] = row.value
    latest = sorted(periods, reverse=True)[:limit]
    return Earnings(
        rows=[
            EarningsRow(
                fiscal_year=year,
                fiscal_period=period,
                period_end=period_end,
                revenue=periods[period_end, year, period].get(Account.REVENUE),
                operating_income=periods[period_end, year, period].get(Account.OPERATING_INCOME),
                net_income=periods[period_end, year, period].get(Account.NET_INCOME),
            )
            for period_end, year, period in latest
        ],
        currency=currency,
        annual=not quarterly,
    )


def recent_disclosures(
    session: Session, symbol_id: int, limit: int = DISCLOSURE_LIMIT
) -> list[Disclosure]:
    """종목 하나의 최근 공시 `limit`건. 접수 시각이 늦은 것부터다."""
    return list(
        session.scalars(
            select(Disclosure)
            .where(Disclosure.symbol_id == symbol_id)
            .order_by(Disclosure.filed_at.desc(), Disclosure.id.desc())
            .limit(limit)
        )
    )


def market_disclosures(
    session: Session, market: Market, limit: int = DASHBOARD_DISCLOSURE_LIMIT
) -> list[tuple[Disclosure, Symbol]]:
    """그 시장의 켜져 있는 관심종목의 최근 공시 `limit`건과 그 종목. 접수 시각이 늦은 것부터다."""
    rows = session.execute(
        select(Disclosure, Symbol)
        .join(Symbol, Symbol.id == Disclosure.symbol_id)
        .where(Symbol.market == market, Symbol.is_watch, Symbol.is_active)
        .order_by(Disclosure.filed_at.desc(), Disclosure.id.desc())
        .limit(limit)
    )
    return [(disclosure, symbol) for disclosure, symbol in rows]


def disclosure_counts(
    session: Session, symbol_ids: Collection[int], start: dt.datetime, end: dt.datetime
) -> dict[int, int]:
    """종목별로 `start` 이상 `end` 미만에 접수된 공시의 수. 공시가 없는 종목은 빠진다."""
    rows = session.execute(
        select(Disclosure.symbol_id, func.count())
        .where(
            Disclosure.symbol_id.in_(symbol_ids),
            Disclosure.filed_at >= start,
            Disclosure.filed_at < end,
        )
        .group_by(Disclosure.symbol_id)
    )
    return {symbol_id: count for symbol_id, count in rows}


def recent_news(session: Session, symbol_id: int, limit: int = NEWS_LIMIT) -> list[News]:
    """종목 하나의 최근 뉴스 `limit`건. 게시 시각이 늦은 것부터다."""
    return list(
        session.scalars(
            select(News)
            .where(News.symbol_id == symbol_id)
            .order_by(News.published_at.desc(), News.id.desc())
            .limit(limit)
        )
    )


def latest_summary(session: Session, symbol_id: int) -> NewsSummary | None:
    """종목 하나의 `date`가 가장 늦은 AI 요약. 요약이 없으면 `None`이다."""
    return session.scalars(
        select(NewsSummary)
        .where(NewsSummary.symbol_id == symbol_id)
        .order_by(NewsSummary.date.desc())
        .limit(1)
    ).first()


def news_counts(
    session: Session, symbol_ids: Collection[int], start: dt.datetime, end: dt.datetime
) -> dict[int, int]:
    """종목별로 `start` 이상 `end` 미만에 게시된 저장 뉴스의 수. 뉴스가 없는 종목은 빠진다."""
    rows = session.execute(
        select(News.symbol_id, func.count())
        .where(
            News.symbol_id.in_(symbol_ids),
            News.published_at >= start,
            News.published_at < end,
        )
        .group_by(News.symbol_id)
    )
    return {symbol_id: count for symbol_id, count in rows}


def next_earnings(
    session: Session, symbol_ids: Collection[int], as_of: dt.date
) -> dict[int, Event]:
    """종목별 다음 실적 발표. 그런 이벤트가 없는 종목은 빠진다.

    켜진 실적 이벤트 가운데 `date`가 `as_of` 이후(당일 포함)인 가장 이른 것이다.
    `Event.date`는 그 지역의 현지 날짜다.
    """
    rows = session.scalars(
        select(Event)
        .where(
            Event.symbol_id.in_(symbol_ids),
            Event.category == EventCategory.EARNINGS,
            Event.is_active,
            Event.date >= as_of,
        )
        .order_by(Event.date.desc(), Event.id.desc())
    )
    # 늦은 것부터 덮어써서 종목마다 가장 이른 것이 남는다(같은 날이면 먼저 저장된 것)
    return {event.symbol_id: event for event in rows if event.symbol_id is not None}


def macro_series(session: Session, active_only: bool = True) -> list[MacroSeries]:
    """거시지표를 화면의 순서(`sort_order`)로 돌려준다. 기본은 켜진 것만이다."""
    query = select(MacroSeries).order_by(MacroSeries.sort_order, MacroSeries.id)
    if active_only:
        query = query.where(MacroSeries.is_active)
    return list(session.scalars(query))


def macro_points(
    session: Session, series: Collection[MacroSeries], start: dt.date | None = None
) -> dict[int, list[MacroPoint]]:
    """지표(id)별 화면에 보이는 값. 날짜 오름차순이며 값이 없는 지표는 빈 목록이다.

    지표마다 조회하지 않도록 한 번에 읽는다. `start`를 주면 그날 이후의 값만 돌려준다.
    """
    query = (
        select(MacroValue.series_id, MacroValue.date, MacroValue.value)
        .where(MacroValue.series_id.in_([item.id for item in series]))
        .order_by(MacroValue.series_id, MacroValue.date)
    )
    if start is not None:
        # `yoy` 값은 한 해 전의 지수가 있어야 낼 수 있다. 그 지표만 더 앞에서부터 읽는다
        yoy_ids = [item.id for item in series if item.display == MacroDisplay.YOY]
        lookback = start - dt.timedelta(days=YOY_LOOKBACK_DAYS)
        query = query.where(
            (MacroValue.date >= start)
            | (MacroValue.series_id.in_(yoy_ids) & (MacroValue.date >= lookback))
        )
    rows: dict[int, list[tuple[dt.date, float]]] = {}
    for series_id, date, value in session.execute(query):
        rows.setdefault(series_id, []).append((date, value))
    return {
        item.id: [
            point
            for point in _display_points(item, rows.get(item.id, []))
            if start is None or point.date >= start
        ]
        for item in series
    }


def _display_points(series: MacroSeries, rows: list[tuple[dt.date, float]]) -> list[MacroPoint]:
    """저장된 값을 화면에 보이는 값으로 바꾼다.

    `yoy` 지표는 `(이번 달 ÷ 12개월 전 − 1) × 100`을 소수 둘째 자리로 낸다. 12개월 전 값이
    없으면(0이어도) 그 달은 뺀다.
    """
    if series.display != MacroDisplay.YOY:
        return [MacroPoint(date, value) for date, value in rows]
    by_month = {(date.year, date.month): value for date, value in rows}
    points = []
    for date, value in rows:
        base = by_month.get((date.year - 1, date.month))
        if base:
            points.append(MacroPoint(date, round((value / base - 1) * 100, 2)))
    return points


def _macro_stat(series: MacroSeries, points: list[MacroPoint], index: int | None) -> MacroStat:
    """`points[index]`를 그 직전 값과 견준다. `index`가 없거나 범위 밖이면 값이 없는 요약이다."""
    in_points = series.unit == POINT_UNIT or series.display == MacroDisplay.YOY
    if index is None or not 0 <= index < len(points):
        return MacroStat(series, in_points)
    point, change = points[index], None
    if index > 0:
        previous = points[index - 1].value
        if in_points:
            change = point.value - previous
        elif previous > 0:  # 0 이하의 값에 대한 등락률은 뜻이 없다
            change = (point.value / previous - 1) * 100
    return MacroStat(series, in_points, point.date, point.value, change)


def macro_stats(
    series: Iterable[MacroSeries], points: Mapping[int, list[MacroPoint]]
) -> list[MacroStat]:
    """지표별 최신 값과 변화. 받은 지표의 순서를 지킨다. `points`는 `macro_points`의 결과다."""
    return [
        _macro_stat(item, points.get(item.id, []), len(points.get(item.id, [])) - 1)
        for item in series
    ]


def macro_impacts(
    event: Event, series_by_code: Mapping[str, MacroSeries], points: Mapping[int, list[MacroPoint]]
) -> list[MacroStat]:
    """이벤트의 관련 지표가 움직인 폭. 관련 지표의 순서이며 없는 지표 코드는 뺀다.

    지표마다 이벤트가 가리키는 값(`macro_event_date`)을 그 직전 값과 견준다. 그런 값이 없으면
    값이 없는 요약이다. 월간 지표는 직전 값이 바로 앞 달의 것일 때만 변화를 낸다.
    """
    impacts = []
    for code in event.related or []:
        series = series_by_code.get(code)
        if series is None:
            continue
        own = points.get(series.id, [])
        index = _event_index(series, own, event.date)
        stat = _macro_stat(series, own, index)
        if (
            series.frequency == MacroFrequency.MONTHLY
            and index  # 직전 값이 있을 때만 본다
            and own[index - 1].date != _month_before(own[index].date)
        ):
            # 전달 값이 빠져 있다. 두 달 전 값과 견준 것을 한 달의 변화로 적지 않는다
            stat = replace(stat, change=None)
        impacts.append(stat)
    return impacts


def macro_event_date(
    series: MacroSeries, points: list[MacroPoint], event_date: dt.date
) -> dt.date | None:
    """이벤트가 가리키는 값의 날짜. 영향 계산과 차트의 점이 함께 쓴다. 없으면 `None`이다.

    `points`는 그 지표의 `macro_points` 결과다.
    - 일별 지표: 이벤트 날짜 이후(당일 포함)의 첫 값. 그 값이 이벤트 날짜에서
      `EVENT_VALUE_MAX_DAYS`일 넘게 뒤면 없는 것으로 본다.
    - 월간 지표: 이벤트 날짜가 속한 달의 직전 달 값(발표가 다룬 달). 월간 값의 날짜는 그달
      1일이라 12월 10일의 발표가 내놓는 값은 11월 1일 자다.
    """
    index = _event_index(series, points, event_date)
    return None if index is None else points[index].date


def _event_index(series: MacroSeries, points: list[MacroPoint], event_date: dt.date) -> int | None:
    """`macro_event_date`가 가리키는 값의 `points` 안 위치."""
    monthly = series.frequency == MacroFrequency.MONTHLY
    target = _month_before(event_date) if monthly else event_date
    index = bisect_left(points, target, key=lambda point: point.date)
    if index == len(points):
        return None
    gap = (points[index].date - target).days
    return index if gap <= (0 if monthly else EVENT_VALUE_MAX_DAYS) else None


def _month_before(date: dt.date) -> dt.date:
    """그 날짜가 속한 달의 직전 달 1일."""
    return (date.replace(day=1) - dt.timedelta(days=1)).replace(day=1)


def events_between(
    session: Session, start: dt.date, end: dt.date, shown_only: bool = True
) -> list[Event]:
    """`start`부터 `end`까지(두 날 포함)의 이벤트. 날짜순이다.

    기본은 거시지표 화면에 보이는 것, 곧 켜진 이벤트 가운데 실적 발표가 아닌 것이다.
    `shown_only`를 끄면 꺼진 것과 실적 발표도 돌려준다(관리 화면).
    """
    query = (
        select(Event).where(Event.date >= start, Event.date <= end).order_by(Event.date, Event.id)
    )
    if shown_only:
        query = query.where(Event.is_active, Event.category != EventCategory.EARNINGS)
    return list(session.scalars(query))


# --- 증시 브리핑의 재료. 모두 날짜를 받아 지난 브리핑에도 쓴다 ---


def market_flows(session: Session, market: Market, day: dt.date) -> dict[str, InvestorFlowDaily]:
    """지수 코드별 그 날짜의 시장 전체 수급 행(원). 그 날짜의 수급이 없는 지수는 빠진다.

    시장 수급은 지수 종목의 수급으로 저장된다. 지수의 순서(`indices`)를 지킨다.
    """
    codes = {symbol.id: symbol.code for symbol in indices(session, market)}
    flows = {
        flow.symbol_id: flow
        for flow in session.scalars(
            select(InvestorFlowDaily).where(
                InvestorFlowDaily.symbol_id.in_(list(codes)), InvestorFlowDaily.date == day
            )
        )
    }
    return {code: flows[symbol_id] for symbol_id, code in codes.items() if symbol_id in flows}


def leading_sectors(
    session: Session, market: Market, day: dt.date
) -> tuple[list[LeadingSector], list[str]]:
    """그 날짜의 주도 섹터(순위순)와 이탈한 그룹의 이름(그룹 id순).

    판정 결과가 없는 날짜는 둘 다 비어 있다.
    """
    rows = session.execute(
        select(LeadingSectorDaily, SectorGroup.name, SectorGroup.kind)
        .join(SectorGroup, SectorGroup.id == LeadingSectorDaily.group_id)
        .where(LeadingSectorDaily.market == market, LeadingSectorDaily.date == day)
        .order_by(LeadingSectorDaily.rank, LeadingSectorDaily.group_id)
    ).all()
    returns: dict[int, dict[int, float]] = {}
    for group_id, days, value in session.execute(
        select(SectorReturn.group_id, SectorReturn.days, SectorReturn.return_pct).where(
            SectorReturn.group_id.in_([row.group_id for row, _, _ in rows]),
            SectorReturn.date == day,
        )
    ):
        returns.setdefault(group_id, {})[days] = value
    sectors = [
        LeadingSector(
            group_id=row.group_id,
            name=name,
            rank=row.rank,
            status=row.status,
            streak_days=row.streak_days,
            returns=returns.get(row.group_id, {}),
            kind=kind,
        )
        for row, name, kind in rows
        if row.status != LeadingStatus.EXIT and row.rank is not None
    ]
    exited = sorted(
        (row.group_id, name) for row, name, _ in rows if row.status == LeadingStatus.EXIT
    )
    return sectors, [name for _, name in exited]


def leading_stocks(session: Session, market: Market, day: dt.date) -> dict[int, list[LeadingStock]]:
    """그 날짜의 그룹(id)별 주도주. 순위순이며 주도주가 없는 그룹은 빠진다."""
    rows = session.execute(
        select(LeadingStockDaily, Symbol)
        .join(Symbol, Symbol.id == LeadingStockDaily.symbol_id)
        .where(LeadingStockDaily.market == market, LeadingStockDaily.date == day)
        .order_by(LeadingStockDaily.group_id, LeadingStockDaily.rank, LeadingStockDaily.symbol_id)
    )
    stocks: dict[int, list[LeadingStock]] = {}
    for row, symbol in rows:
        stocks.setdefault(row.group_id, []).append(
            LeadingStock(
                symbol.id,
                symbol.name,
                row.return_pct,
                row.trade_value,
                symbol.currency,
                symbol.code,
            )
        )
    return stocks


# --- 섹터 화면과 지난 브리핑 ---


def benchmark_day(session: Session, market: Market) -> dt.date | None:
    """그 시장 기준 지수(`leading.benchmark`)의 마지막 일봉 날짜. 일봉이 없으면 `None`이다."""
    code = settings.get(session, "leading.benchmark").get(market)
    return session.scalar(
        select(func.max(PriceDaily.date))
        .join(Symbol, Symbol.id == PriceDaily.symbol_id)
        .where(Symbol.market == market, Symbol.code == code, Symbol.kind == SymbolKind.INDEX)
    )


def leading_history(session: Session, market: Market, limit: int = 60) -> list[LeadingSpan]:
    """판정 결과가 있는 최근 `limit`개 날짜 안에서 주도 섹터였던 구간. 진입이 늦은 것부터다.

    진입일은 그 구간이 신규 진입한 날이다(창보다 앞이어도 그 날짜다). 창의 첫날에 이탈만 한
    구간은 창 안에서 주도 섹터인 날이 없어 뺀다.
    """
    days = list(
        session.scalars(
            select(LeadingSectorDaily.date)
            .where(LeadingSectorDaily.market == market)
            .distinct()
            .order_by(LeadingSectorDaily.date.desc())
            .limit(limit)
        )
    )
    if not days:
        return []
    start = days[-1]
    rows = session.execute(
        select(LeadingSectorDaily, SectorGroup.name)
        .join(SectorGroup, SectorGroup.id == LeadingSectorDaily.group_id)
        .where(LeadingSectorDaily.market == market, LeadingSectorDaily.date >= start)
        .order_by(LeadingSectorDaily.date)
    ).all()
    # 창의 첫 행이 유지인 구간은 창보다 앞에서 시작했다. 그 신규 진입일을 한 번에 읽는다
    carried = {row.group_id for row, _ in rows if row.status == LeadingStatus.KEEP}
    entered_before: dict[int, dt.date] = dict(
        session.execute(
            select(LeadingSectorDaily.group_id, func.max(LeadingSectorDaily.date))
            .where(
                LeadingSectorDaily.market == market,
                LeadingSectorDaily.group_id.in_(carried),
                LeadingSectorDaily.status == LeadingStatus.NEW,
                LeadingSectorDaily.date < start,
            )
            .group_by(LeadingSectorDaily.group_id)
        ).all()
    )
    spans: list[LeadingSpan] = []
    current: dict[int, LeadingSpan] = {}  # 그룹별로 아직 이탈하지 않은 구간
    for row, name in rows:
        span = current.pop(row.group_id, None)
        if row.status == LeadingStatus.EXIT:
            if span is not None:
                spans.append(replace(span, exited=row.date, days=row.streak_days))
            continue
        if span is None or row.status == LeadingStatus.NEW:
            entered = row.date
            if row.status == LeadingStatus.KEEP:
                entered = entered_before.get(row.group_id, row.date)
            span = LeadingSpan(row.group_id, name, entered, None, row.streak_days)
        current[row.group_id] = replace(span, days=row.streak_days)
    spans.extend(current.values())
    return sorted(spans, key=lambda span: (-span.entered.toordinal(), span.group_id))


def sector_history(session: Session, group_id: int, limit: int = 60) -> list[LeadingSectorDaily]:
    """그 그룹의 판정 행(날짜, 순위, 점수, 상태, 연속 일수) `limit`개. 최근 것부터다."""
    return list(
        session.scalars(
            select(LeadingSectorDaily)
            .where(LeadingSectorDaily.group_id == group_id)
            .order_by(LeadingSectorDaily.date.desc())
            .limit(limit)
        )
    )


def sector_returns(session: Session, group_id: int) -> list[tuple[dt.date, dict[int, float]]]:
    """그 그룹의 저장된 기간 수익률 전체. 날짜 오름차순의 (날짜, 기간별 수익률(%))이다."""
    points: dict[dt.date, dict[int, float]] = {}
    for date, days, value in session.execute(
        select(SectorReturn.date, SectorReturn.days, SectorReturn.return_pct)
        .where(SectorReturn.group_id == group_id)
        .order_by(SectorReturn.date, SectorReturn.days)
    ):
        points.setdefault(date, {})[days] = value
    return list(points.items())


def sector_members(
    session: Session, group: SectorGroup, day: dt.date | None
) -> list[SectorMemberRow]:
    """그 그룹의 현재 구성 종목과 `day`의 주도주 순위. `day`가 없으면 순위 없이 돌려준다.

    테마는 `sector_member`의 마지막 수집 값을, 대표 ETF와 사용자 정의 그룹은 그 날짜의 주도주만
    값을 채운다. 주도주(순위순) 다음에 수익률이 높은 순이고, 값 없는 종목은 이름순으로 뒤다.
    """
    rows = session.execute(
        select(SectorMember, Symbol, LeadingStockDaily)
        .join(Symbol, Symbol.id == SectorMember.symbol_id)
        .outerjoin(
            LeadingStockDaily,
            (LeadingStockDaily.market == group.market)
            & (LeadingStockDaily.date == day)
            & (LeadingStockDaily.group_id == SectorMember.group_id)
            & (LeadingStockDaily.symbol_id == SectorMember.symbol_id),
        )
        .where(SectorMember.group_id == group.id)
    )
    members: list[SectorMemberRow] = []
    for member, symbol, stock in rows:
        if group.kind == SectorGroupKind.THEME:
            values = (member.return_pct, member.trade_value)
        else:
            values = (None, None) if stock is None else (stock.return_pct, stock.trade_value)
        members.append(SectorMemberRow(symbol, *values, None if stock is None else stock.rank))
    return sorted(
        members,
        key=lambda row: (
            row.rank is None,
            row.rank or 0,
            row.return_pct is None,
            -(row.return_pct or 0.0),
            row.symbol.name,
        ),
    )


def sector_groups(
    session: Session,
    market: Market,
    name: str = "",
    kind: str | None = None,
    active: bool | None = None,
) -> list[SectorGroupRow]:
    """그 시장의 섹터 그룹과 요약. 이름순이다.

    `name`은 이름에 든 글자, `kind`는 종류, `active`는 켜짐(`True`)·꺼짐(`False`)으로 거른다.
    """
    conditions = [SectorGroup.market == market]
    if name:
        conditions.append(SectorGroup.name.contains(name, autoescape=True))
    if kind is not None:
        conditions.append(SectorGroup.kind == kind)
    if active is not None:
        conditions.append(SectorGroup.is_active == active)
    return _sector_group_rows(session, market, conditions)


def sector_group(session: Session, group_id: int) -> SectorGroupRow | None:
    """섹터 그룹 하나와 그 요약. 꺼진 그룹도 돌려주며 없는 id는 `None`이다."""
    group = session.get(SectorGroup, group_id)
    if group is None:
        return None
    return _sector_group_rows(session, Market(group.market), [SectorGroup.id == group_id])[0]


def _sector_group_rows(
    session: Session, market: Market, conditions: list[ColumnElement[bool]]
) -> list[SectorGroupRow]:
    """조건에 맞는 그룹의 요약. 구성 종목 수와 주도 섹터 여부를 그룹마다 조회하지 않는다."""
    counts = (
        select(SectorMember.group_id, func.count().label("count"))
        .group_by(SectorMember.group_id)
        .subquery()
    )
    rows = session.execute(
        select(SectorGroup, func.coalesce(counts.c.count, 0), Symbol.code)
        .outerjoin(counts, counts.c.group_id == SectorGroup.id)
        .outerjoin(Symbol, Symbol.id == SectorGroup.etf_symbol_id)
        .where(*conditions)
        .order_by(SectorGroup.name, SectorGroup.id)
    ).all()
    last_day = (
        select(func.max(LeadingSectorDaily.date))
        .where(LeadingSectorDaily.market == market)
        .scalar_subquery()
    )
    leaders = set(
        session.scalars(
            select(LeadingSectorDaily.group_id).where(
                LeadingSectorDaily.market == market,
                LeadingSectorDaily.date == last_day,
                LeadingSectorDaily.status != LeadingStatus.EXIT,
            )
        )
    )
    return [
        SectorGroupRow(group, count, etf_code, group.id in leaders)
        for group, count, etf_code in rows
    ]


def briefing_days(session: Session, market: Market) -> list[dt.date]:
    """그 시장의 브리핑이 저장된 날짜. 오름차순이다."""
    return list(
        session.scalars(
            select(MarketBriefing.date)
            .where(MarketBriefing.market == market)
            .order_by(MarketBriefing.date)
        )
    )


def briefing_macro(session: Session, market: Market, day: dt.date) -> list[MacroStat]:
    """그 시장의 브리핑에 싣는 거시지표의 `day`까지의 최신 값과 변화.

    설정 `briefing.macro`의 순서다. 설정에 적혔지만 없거나 꺼진 지표는 뺀다. 최신 두 값만
    쓰므로 최근 값만 읽는다.
    """
    codes = settings.get(session, "briefing.macro").get(market, [])
    by_code = {series.code: series for series in macro_series(session)}
    chosen = [by_code[code] for code in codes if code in by_code]
    points = macro_points(session, chosen, day - dt.timedelta(days=MACRO_STAT_DAYS))
    return macro_stats(
        chosen,
        {
            series_id: [point for point in own if point.date <= day]
            for series_id, own in points.items()
        },
    )


def key_events(session: Session, start: dt.date, end: dt.date) -> list[Event]:
    """`start`부터 `end`까지(두 날 포함)의 핵심 이벤트. 날짜순이다.

    켜진 이벤트 가운데 중요도가 높고 실적 발표가 아닌 것이다. 지역은 가리지 않는다.
    """
    return [
        event
        for event in events_between(session, start, end)
        if event.importance == Importance.HIGH
    ]


def disclosures_between(
    session: Session, market: Market, start: dt.datetime, end: dt.datetime
) -> list[tuple[Disclosure, Symbol]]:
    """그 시장의 켜져 있는 관심종목(주식)의 `start` 이상 `end` 미만에 접수된 공시와 그 종목.

    접수순이다. 한 회사의 두 종목에 저장된 같은 공시는 먼저 나온 종목의 것만 남긴다.
    """
    rows = session.execute(
        select(Disclosure, Symbol)
        .join(Symbol, Symbol.id == Disclosure.symbol_id)
        .where(
            Symbol.market == market,
            Symbol.kind == SymbolKind.STOCK,
            Symbol.is_watch,
            Symbol.is_active,
            Disclosure.filed_at >= start,
            Disclosure.filed_at < end,
        )
        .order_by(Disclosure.filed_at, Disclosure.id)
    )
    found: dict[tuple[str, str], tuple[Disclosure, Symbol]] = {}
    for disclosure, symbol in rows:
        found.setdefault((disclosure.source, disclosure.source_id), (disclosure, symbol))
    return list(found.values())


def news_summaries(
    session: Session, symbol_ids: Collection[int], day: dt.date
) -> dict[int, NewsSummary]:
    """종목별 그 날짜(`date`)의 AI 요약. 그 날짜의 요약이 없는 종목은 빠진다."""
    rows = session.scalars(
        select(NewsSummary).where(NewsSummary.symbol_id.in_(symbol_ids), NewsSummary.date == day)
    )
    return {summary.symbol_id: summary for summary in rows}


def market_briefing(session: Session, market: Market, day: dt.date) -> MarketBriefing | None:
    """그 시장의 그 날짜에 저장된 브리핑. 없으면 `None`이다."""
    return session.scalars(
        select(MarketBriefing).where(MarketBriefing.market == market, MarketBriefing.date == day)
    ).one_or_none()


def last_ai_briefing_at(session: Session, market: Market, before: dt.date) -> dt.datetime | None:
    """`before`보다 앞선 날짜의, AI 문장이 있는 마지막 브리핑을 만든 시각(UTC). 없으면 `None`이다.

    다음 AI 요약이 볼 뉴스의 기준 시각이다. 같은 날 다시 만들어도 기준이 바뀌지 않게 그 날짜의
    브리핑은 보지 않는다.
    """
    return session.scalar(
        select(MarketBriefing.created_at)
        .where(
            MarketBriefing.market == market,
            MarketBriefing.date < before,
            MarketBriefing.ai_text.is_not(None),
        )
        .order_by(MarketBriefing.date.desc())
        .limit(1)
    )


def finished_run_since(session: Session, job: str, since: dt.datetime) -> CollectRun | None:
    """`since` 이후(그 시각 포함)에 시작해 끝난 그 작업의 마지막 실행. 없으면 `None`이다.

    끝난 실행은 성공이거나 실패 대상을 남긴 실패다(`failed_targets`로 읽는다). 예외로 끝난 실행과
    건너뛴 실행은 대상을 다 돌지 못한 것이어서 세지 않는다. 일봉만 받은 실행(`BARS_ONLY_NOTE`)도
    섹터 수집과 판정을 하지 않아 세지 않는다.
    """
    runs = session.scalars(
        select(CollectRun)
        .where(
            CollectRun.job == job,
            CollectRun.started_at >= since,
            (CollectRun.status == RunStatus.SUCCESS)
            | (
                (CollectRun.status == RunStatus.FAILED)
                & CollectRun.error_message.startswith(FAILED_TARGETS_PREFIX, autoescape=True)
            ),
        )
        .order_by(CollectRun.id.desc())
    )
    return next(
        (run for run in runs if BARS_ONLY_NOTE not in (run.error_message or "").split("\n")), None
    )
