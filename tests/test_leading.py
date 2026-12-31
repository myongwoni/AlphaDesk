"""주도 섹터·주도주 판정. 규칙은 표 형태의 입력으로, 저장은 임시 DB로 시험한다."""

import datetime as dt

import pytest
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session

from alpha_desk import leading, models, settings
from alpha_desk.collectors import JobContext
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import LeadingStatus, Market, SectorGroupKind, SymbolKind
from alpha_desk.leading import GroupRow, Rules, SectorResult, StockRow, judge_day, pick_stocks

THEME, ETF = SectorGroupKind.THEME, SectorGroupKind.ETF
NEW, KEEP, EXIT = LeadingStatus.NEW, LeadingStatus.KEEP, LeadingStatus.EXIT
RULES = Rules(
    periods=(20, 60),
    top_n=5,
    keep_rank=8,
    min_members=3,
    overlap_pct=50,
    candidate_count=20,
    stock_pool=5,
    stocks_per_sector=3,
)
INDEX = (3.0, 8.0)  # 지수의 20일·60일 수익률


def _row(
    group_id: int, r20: float, r60: float, kind: str = ETF, count: int | None = None
) -> GroupRow:
    return GroupRow(group_id, kind, (r20, r60), count)


def _rules(**changes: object) -> Rules:
    return Rules(**{**RULES.__dict__, **changes})


def _leaders(results: list[SectorResult]) -> list[tuple[int, int | None, str, int]]:
    """주도 섹터의 (그룹, 순위, 상태, 연속 일수). 이탈은 뺀다."""
    return [(r.group_id, r.rank, r.status, r.streak_days) for r in results if r.status != EXIT]


# --- 판정 규칙 ---


def test_judge_day_spec_example() -> None:
    """DG04 2절의 예시. 1 조선, 2 방산, 3 원자력, 4 은행, 5 2차전지."""
    rows = [_row(1, 18, 45), _row(2, 12, 30), _row(3, 9, 10), _row(4, 1, 12), _row(5, 6, -4)]
    results = judge_day(rows, INDEX, {}, {}, RULES)
    assert results == [
        SectorResult(1, 1, 100.0, NEW, 1),
        SectorResult(2, 2, 75.0, NEW, 1),
        SectorResult(3, 3, 37.5, NEW, 1),
    ]


@pytest.mark.parametrize(
    ("r20", "r60"),
    [
        (-1.0, 50.0),  # 20일이 0 이하
        (50.0, 0.0),  # 60일이 0 이하
        (3.0, 50.0),  # 20일이 지수와 같음
        (50.0, 7.9),  # 60일이 지수보다 낮음
    ],
)
def test_judge_day_unqualified_group_is_dropped(r20: float, r60: float) -> None:
    results = judge_day([_row(1, r20, r60), _row(2, 4, 9)], INDEX, {}, {}, RULES)
    assert [r.group_id for r in results] == [2]


def test_judge_day_index_below_zero_still_needs_positive_return() -> None:
    """하락장: 지수보다 높아도 0보다 크지 않으면 주도 섹터가 없다."""
    assert judge_day([_row(1, -1, -2), _row(2, -3, -4)], (-5.0, -6.0), {}, {}, RULES) == []


def test_judge_day_min_members_applies_to_theme_only() -> None:
    rows = [
        _row(1, 30, 30, THEME, 2),  # 종목이 모자란 테마
        _row(2, 20, 20, THEME, 3),
        _row(3, 10, 10, THEME, None),  # 종목 수를 모르는 테마
        _row(4, 5, 9, ETF, None),
    ]
    results = judge_day(rows, INDEX, {}, {}, RULES)
    # 대상이 2와 4뿐이라 백분위도 둘 사이에서 매긴다
    assert results == [SectorResult(2, 1, 100.0, NEW, 1), SectorResult(4, 2, 0.0, NEW, 1)]


def test_judge_day_single_target_scores_100() -> None:
    assert judge_day([_row(1, 5, 9)], INDEX, {}, {}, RULES) == [SectorResult(1, 1, 100.0, NEW, 1)]


def test_judge_day_same_return_same_percentile() -> None:
    rows = [_row(1, 10, 20), _row(2, 10, 20), _row(3, 5, 9)]
    results = judge_day(rows, INDEX, {}, {}, RULES)
    assert [(r.group_id, r.rank, r.score) for r in results] == [
        (1, 1, 100.0),
        (2, 2, 100.0),
        (3, 3, 0.0),
    ]


def test_judge_day_tie_prefers_higher_first_period_return() -> None:
    rows = [_row(1, 10, 20), _row(2, 20, 10)]  # 점수는 둘 다 50
    results = judge_day(rows, INDEX, {}, {}, _rules(top_n=1))
    assert _leaders(results) == [(2, 1, NEW, 1)]


@pytest.mark.parametrize(
    ("common", "kept"),
    [(2, [1]), (1, [1, 2])],  # 작은 쪽 4종목 중 2종목(50%)이면 뺀다. 1종목(25%)이면 남긴다
)
def test_judge_day_overlap_boundary(common: int, kept: list[int]) -> None:
    members = {1: set(range(10)), 2: set(range(10 - common, 14 - common))}
    results = judge_day([_row(1, 20, 20), _row(2, 10, 10)], INDEX, members, {}, RULES)
    assert [r.group_id for r in results] == kept


def test_judge_day_overlap_uses_smaller_group() -> None:
    """큰 그룹의 20%뿐이어도 작은 그룹의 전부면 겹친 것이다."""
    members = {1: {1, 2}, 2: set(range(1, 11))}
    results = judge_day([_row(1, 10, 10), _row(2, 20, 20)], INDEX, members, {}, RULES)
    assert _leaders(results) == [(2, 1, NEW, 1)]


def test_judge_day_overlap_keeps_previous_leader_first() -> None:
    members = {1: {1, 2, 3}, 2: {1, 2, 3}}
    results = judge_day([_row(1, 10, 10), _row(2, 20, 20)], INDEX, members, {1: 4}, RULES)
    assert _leaders(results) == [(1, 1, KEEP, 5)]


def test_judge_day_overlap_chain_compares_with_kept_only() -> None:
    """2는 1과 겹쳐 빠지고, 3은 빠진 2와만 겹치므로 남는다."""
    members = {1: {1, 2}, 2: {2, 3}, 3: {3, 4}}
    rows = [_row(1, 30, 30), _row(2, 20, 20), _row(3, 10, 10)]
    assert _leaders(judge_day(rows, INDEX, members, {}, RULES)) == [(1, 1, NEW, 1), (3, 2, NEW, 1)]


def test_judge_day_group_without_members_never_overlaps() -> None:
    rows = [_row(1, 30, 30), _row(2, 20, 20)]
    assert len(judge_day(rows, INDEX, {1: set(), 2: {1}}, {}, RULES)) == 2


def test_judge_day_top_n_and_keep_rank_boundaries() -> None:
    """그룹 n은 n위다. 전 거래일 주도 섹터는 8위까지, 새 그룹은 5위까지다."""
    rows = [_row(n, 100 - n, 100 - n) for n in range(1, 10)]
    results = judge_day(rows, INDEX, {}, {6: 2, 8: 3, 9: 7}, RULES)
    assert _leaders(results) == [
        (1, 1, NEW, 1),
        (2, 2, NEW, 1),
        (3, 3, NEW, 1),
        (4, 4, NEW, 1),
        (5, 5, NEW, 1),
        (6, 6, KEEP, 3),
        (8, 8, KEEP, 4),
    ]
    assert results[-1] == SectorResult(9, None, 0.0, EXIT, 7)


def test_judge_day_candidate_count_limits_candidates_but_not_previous_leaders() -> None:
    members = {1: {1, 2}, 2: {1, 2}}  # 상위 둘이 겹친다
    rows = [_row(1, 40, 40), _row(2, 30, 30), _row(3, 20, 20), _row(4, 10, 10)]
    rules = _rules(candidate_count=2)
    assert _leaders(judge_day(rows, INDEX, members, {}, rules)) == [(1, 1, NEW, 1)]
    # 후보 수 밖이어도 전 거래일 주도 섹터는 후보다
    assert _leaders(judge_day(rows, INDEX, members, {4: 1}, rules)) == [
        (1, 1, NEW, 1),
        (4, 2, KEEP, 2),
    ]


def test_judge_day_exit_score_only_when_target() -> None:
    rows = [_row(1, 20, 20), _row(2, 1, 1), _row(3, 5, 5, THEME, 1)]
    results = judge_day(rows, INDEX, {}, {2: 3, 3: 2, 4: 9}, RULES)
    assert results == [
        SectorResult(1, 1, 100.0, NEW, 1),
        SectorResult(2, None, 0.0, EXIT, 3),  # 대상이지만 자격 탈락
        SectorResult(3, None, None, EXIT, 2),  # 종목이 모자라 대상이 아님
        SectorResult(4, None, None, EXIT, 9),  # 값이 없음
    ]


def test_judge_day_no_rows() -> None:
    assert judge_day([], INDEX, {}, {}, RULES) == []


def test_pick_stocks_spec_example() -> None:
    """DG04 3절의 예시. 1~6이 A~F다(거래대금은 억 원)."""
    stocks = [
        StockRow(1, 40, 300),
        StockRow(2, 32, 5000),
        StockRow(3, 25, 1200),
        StockRow(4, 20, 150),
        StockRow(5, 15, 2000),
        StockRow(6, 8, 9000),
    ]
    assert [stock.symbol_id for stock in pick_stocks(stocks, RULES)] == [2, 5, 3]


def test_pick_stocks_fewer_than_three_candidates() -> None:
    stocks = [StockRow(1, 5, 10), StockRow(2, 0, 999), StockRow(3, -3, 999), StockRow(4, 1, 20)]
    assert [stock.symbol_id for stock in pick_stocks(stocks, RULES)] == [4, 1]
    assert pick_stocks([], RULES) == []


# --- 저장 ---

DATES = [dt.date(2026, 9, 1) + dt.timedelta(days=offset) for offset in range(70)]
# 60일 수익률을 구할 수 있는 첫 지수 날짜부터다
T0, T1, T2 = DATES[60], DATES[61], DATES[62]


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config=config, session_factory=create_session_factory(engine))


def _symbol(session: Session, code: str, market: Market = Market.KR, kind: str = "stock") -> int:
    symbol = models.Symbol(market=market, code=code, name=code, kind=kind, currency="KRW")
    session.add(symbol)
    session.flush()
    return symbol.id


def _bars(
    session: Session,
    symbol_id: int,
    dates: list[dt.date],
    closes: list[float] | None = None,
    volume: int = 0,
    trade_value: int | None = None,
) -> None:
    for index, date in enumerate(dates):
        close = 100.0 if closes is None else closes[index]
        session.add(
            models.PriceDaily(
                symbol_id=symbol_id,
                date=date,
                open=close,
                high=close,
                low=close,
                close=close,
                volume=volume,
                trade_value=trade_value,
            )
        )


def _index(session: Session, count: int, market: Market = Market.KR) -> None:
    """수익률이 0인 기준 지수의 일봉을 `DATES`의 앞 `count`일에 넣는다."""
    code = {Market.KR: "KOSPI", Market.US: "SPX"}[market]
    _bars(session, _symbol(session, code, market, SymbolKind.INDEX), DATES[:count])


def _group(
    session: Session,
    name: str,
    kind: str = THEME,
    market: Market = Market.KR,
    is_active: bool = True,
) -> int:
    group = models.SectorGroup(market=market, kind=kind, name=name, is_active=is_active)
    session.add(group)
    session.flush()
    return group.id


def _values(
    session: Session, group_id: int, date: dt.date, r20: float, r60: float, count: int | None = 5
) -> None:
    """그 날짜의 기간 수익률과(구성 종목 수가 있으면) 일간 값을 넣는다."""
    session.add(models.SectorReturn(group_id=group_id, date=date, days=20, return_pct=r20))
    session.add(models.SectorReturn(group_id=group_id, date=date, days=60, return_pct=r60))
    if count is not None:
        session.add(
            models.SectorDaily(group_id=group_id, date=date, change_pct=0.0, member_count=count)
        )


def _sectors(session: Session, market: Market = Market.KR) -> list[tuple[object, ...]]:
    session.expire_all()
    rows = session.execute(
        select(
            models.LeadingSectorDaily.date,
            models.LeadingSectorDaily.group_id,
            models.LeadingSectorDaily.rank,
            models.LeadingSectorDaily.status,
            models.LeadingSectorDaily.streak_days,
        )
        .where(models.LeadingSectorDaily.market == market)
        .order_by(
            models.LeadingSectorDaily.date,
            models.LeadingSectorDaily.rank.is_(None),
            models.LeadingSectorDaily.rank,
        )
    )
    return [tuple(row) for row in rows]


def _stocks(session: Session, market: Market = Market.KR) -> list[tuple[object, ...]]:
    session.expire_all()
    rows = session.execute(
        select(
            models.LeadingStockDaily.date,
            models.LeadingStockDaily.group_id,
            models.LeadingStockDaily.rank,
            models.LeadingStockDaily.symbol_id,
            models.LeadingStockDaily.return_pct,
            models.LeadingStockDaily.trade_value,
        )
        .where(models.LeadingStockDaily.market == market)
        .order_by(
            models.LeadingStockDaily.date,
            models.LeadingStockDaily.group_id,
            models.LeadingStockDaily.rank,
        )
    )
    return [tuple(row) for row in rows]


def test_judge_first_day_then_keep_and_exit(context: JobContext, session: Session) -> None:
    _index(session, 62)
    one, two = _group(session, "조선"), _group(session, "방산")
    _values(session, one, T0, 10, 10)
    _values(session, two, T0, 5, 5)
    _values(session, one, T1, 10, 10)
    _values(session, two, T1, -1, 5)
    session.commit()

    result = leading.judge(context, Market.KR)

    assert result.row_count == 4
    assert result.notes == ()
    assert result.failed_targets == ()
    assert _sectors(session) == [
        (T0, one, 1, "new", 1),
        (T0, two, 2, "new", 1),
        (T1, one, 1, "keep", 2),
        (T1, two, None, "exit", 1),
    ]
    scores = dict(
        session.execute(
            select(models.LeadingSectorDaily.group_id, models.LeadingSectorDaily.score).where(
                models.LeadingSectorDaily.date == T1
            )
        ).all()
    )
    assert scores == {one: 100.0, two: 0.0}  # 이탈한 그룹도 그날 대상이면 점수를 남긴다


def test_judge_twice_gives_same_rows(context: JobContext, session: Session) -> None:
    _index(session, 62)
    one, two = _group(session, "조선"), _group(session, "방산")
    for day in (T0, T1):
        _values(session, one, day, 10, 10)
        _values(session, two, day, 5, 5)
    session.commit()

    leading.judge(context, Market.KR)
    before = _sectors(session)
    result = leading.judge(context, Market.KR)

    # 결과가 있는 마지막 날짜(T1)만 다시 쓴다
    assert result.row_count == 2
    assert _sectors(session) == before
    assert [row[4] for row in before] == [1, 1, 2, 2]


def test_judge_keeps_last_judged_day_when_members_changed(
    context: JobContext, session: Session
) -> None:
    _index(session, 62)
    one, two = _group(session, "조선"), _group(session, "조선기자재")
    _values(session, one, T0, 10, 10)
    _values(session, two, T0, 5, 5)
    session.commit()
    leading.judge(context, Market.KR)
    first_day = [(T0, one, 1, "new", 1), (T0, two, 2, "new", 1)]
    assert _sectors(session) == first_day

    # 다음 날: 두 그룹의 구성이 겹치게 바뀐다. 전날을 지금 구성으로 다시 판정하면 `two`가 빠진다
    shared = _symbol(session, "000001")
    session.add(models.SectorMember(group_id=one, symbol_id=shared))
    session.add(models.SectorMember(group_id=two, symbol_id=shared))
    _values(session, one, T1, 10, 10)
    _values(session, two, T1, 5, 5)
    session.commit()

    result = leading.judge(context, Market.KR)

    # 전날 행은 그대로이고, 연속 일수는 저장된 전날 값에서 이어진다
    second_day = [(T1, one, 1, "keep", 2), (T1, two, None, "exit", 1)]
    assert result.row_count == 2
    assert _sectors(session) == first_day + second_day

    # 같은 날 다시 실행하면 그날만 지금 구성으로 덮어쓴다
    session.execute(delete(models.SectorMember))
    session.commit()
    result = leading.judge(context, Market.KR)

    assert result.row_count == 2
    assert _sectors(session) == [*first_day, (T1, one, 1, "keep", 2), (T1, two, 2, "keep", 2)]


def test_judge_skips_unjudgeable_day_and_streak_continues(
    context: JobContext, session: Session
) -> None:
    _index(session, 63)
    ids = [_group(session, name) for name in ("조선", "방산", "원자력")]
    for group_id in ids:
        _values(session, group_id, T0, 10, 10)
        _values(session, group_id, T2, 10, 10)
    _values(session, ids[0], T1, 10, 10)  # 3개 중 1개만 값이 있어 판정하지 않는다
    session.commit()

    leading.judge(context, Market.KR)

    rows = _sectors(session)
    assert {row[0] for row in rows} == {T0, T2}
    assert [row[3:] for row in rows if row[0] == T2] == [("keep", 2)] * 3


def test_judge_half_of_active_groups_is_enough(context: JobContext, session: Session) -> None:
    _index(session, 61)
    one = _group(session, "조선")
    _group(session, "방산")
    _group(session, "꺼진 테마", is_active=False)
    off = _group(session, "값만 있는 꺼진 테마", is_active=False)
    _values(session, one, T0, 10, 10)
    _values(session, off, T0, 90, 90)
    session.commit()

    result = leading.judge(context, Market.KR)

    assert result.notes == ()
    assert _sectors(session) == [(T0, one, 1, "new", 1)]  # 꺼진 그룹은 대상이 아니다


def test_judge_notes_when_last_day_is_not_judgeable(context: JobContext, session: Session) -> None:
    _index(session, 62)
    ids = [_group(session, name) for name in ("조선", "방산", "원자력")]
    for group_id in ids:
        _values(session, group_id, T0, 10, 10)
    _values(session, ids[0], T1, 10, 10)
    session.commit()

    result = leading.judge(context, Market.KR)

    assert result.row_count == 3
    assert result.notes == (f"판정 안 함: KR {T1:%y/%m/%d} (값 있는 그룹 1/3)",)
    assert {row[0] for row in _sectors(session)} == {T0}


def test_judge_without_index_bars(context: JobContext, session: Session) -> None:
    one = _group(session, "조선")
    _values(session, one, T0, 10, 10)
    session.commit()

    result = leading.judge(context, Market.KR)

    assert result.row_count == 0
    assert result.notes == ("판정 안 함: KR (지수 일봉 없음)",)
    assert _sectors(session) == []


def test_judge_index_bars_too_few_for_returns(context: JobContext, session: Session) -> None:
    _index(session, 60)  # 60일 수익률에는 61개가 필요하다
    one = _group(session, "조선")
    _values(session, one, DATES[59], 10, 10)
    session.commit()

    result = leading.judge(context, Market.KR)

    assert result.notes == (f"판정 안 함: KR {DATES[59]:%y/%m/%d} (지수 일봉 부족)",)
    assert _sectors(session) == []


def test_judge_no_leading_sector_writes_nothing(context: JobContext, session: Session) -> None:
    _index(session, 61)
    _values(session, _group(session, "조선"), T0, -1, -1)
    session.commit()

    result = leading.judge(context, Market.KR)

    assert (result.row_count, result.notes) == (0, ())
    assert _sectors(session) == []


def test_judge_markets_are_separate(context: JobContext, session: Session) -> None:
    _index(session, 61)
    _index(session, 61, Market.US)
    kr = _group(session, "조선")
    us = _group(session, "기술", ETF, Market.US)
    _values(session, kr, T0, 10, 10)
    _values(session, us, T0, 10, 10, count=None)
    session.commit()

    leading.judge(context, Market.KR)

    assert _sectors(session) == [(T0, kr, 1, "new", 1)]
    assert _sectors(session, Market.US) == []


def test_judge_setting_changes_result(context: JobContext, session: Session) -> None:
    _index(session, 61)
    one, two = _group(session, "조선"), _group(session, "방산")
    _values(session, one, T0, 10, 10)
    _values(session, two, T0, 5, 5)
    session.commit()
    leading.judge(context, Market.KR)
    assert len(_sectors(session)) == 2

    settings.put(session, "leading.top_n", 1)
    session.commit()
    leading.judge(context, Market.KR)

    assert _sectors(session) == [(T0, one, 1, "new", 1)]


def test_judge_overlap_uses_current_members(context: JobContext, session: Session) -> None:
    _index(session, 61)
    one, two = _group(session, "조선"), _group(session, "조선기자재")
    _values(session, one, T0, 10, 10)
    _values(session, two, T0, 5, 5)
    for code in ("000001", "000002"):
        symbol_id = _symbol(session, code)
        session.add(models.SectorMember(group_id=one, symbol_id=symbol_id))
        session.add(models.SectorMember(group_id=two, symbol_id=symbol_id))
    session.commit()

    leading.judge(context, Market.KR)

    assert _sectors(session) == [(T0, one, 1, "new", 1)]


def test_judge_theme_stocks_only_on_last_collected_day(
    context: JobContext, session: Session
) -> None:
    _index(session, 61)
    one = _group(session, "조선")
    _values(session, one, T0, 10, 10)
    ids = [_symbol(session, f"00000{n}") for n in range(1, 5)]
    values = [(30.0, 100), (20.0, 300), (10.0, 200), (-5.0, 900)]
    for symbol_id, (return_pct, trade_value) in zip(ids, values, strict=True):
        session.add(
            models.SectorMember(
                group_id=one, symbol_id=symbol_id, return_pct=return_pct, trade_value=trade_value
            )
        )
    session.add(models.SectorMember(group_id=one, symbol_id=_symbol(session, "000009")))  # 값 없음
    session.commit()

    leading.judge(context, Market.KR)

    first = [
        (T0, one, 1, ids[1], 20.0, 300),
        (T0, one, 2, ids[2], 10.0, 200),
        (T0, one, 3, ids[0], 30.0, 100),
    ]
    assert _stocks(session) == first

    # 다음 날 수집: 종목별 값이 바뀐다. 지난 날짜의 주도주는 그대로 두고 새 날짜만 만든다
    _bars(
        session, session.scalar(select(models.Symbol.id).where(models.Symbol.code == "KOSPI")), [T1]
    )
    _values(session, one, T1, 10, 10)
    member = session.get(models.SectorMember, (one, ids[0]))
    member.trade_value = 5000
    session.commit()

    leading.judge(context, Market.KR)
    after = _stocks(session)
    assert after[:3] == first
    assert after[3:] == [
        (T1, one, 1, ids[0], 30.0, 5000),
        (T1, one, 2, ids[1], 20.0, 300),
        (T1, one, 3, ids[2], 10.0, 200),
    ]

    # 시작일을 앞당겨 다시 계산해도 같다
    result = leading.judge(context, Market.KR, start=T0)
    assert result.row_count == 2
    assert _stocks(session) == after
    assert _sectors(session) == [(T0, one, 1, "new", 1), (T1, one, 1, "keep", 2)]


def test_judge_recalculation_removes_stocks_of_dropped_sector(
    context: JobContext, session: Session
) -> None:
    _index(session, 62)
    one, two = _group(session, "조선"), _group(session, "방산")
    for day in (T0, T1):
        _values(session, one, day, 10, 10)
        _values(session, two, day, 5, 5)
    for group_id, code in ((one, "000001"), (two, "000002")):
        session.add(
            models.SectorMember(
                group_id=group_id, symbol_id=_symbol(session, code), return_pct=5.0, trade_value=1
            )
        )
    session.commit()
    leading.judge(context, Market.KR, start=T1)  # T1의 주도주만 있는 상태를 만든다
    assert {row[:2] for row in _stocks(session)} == {(T1, one), (T1, two)}

    settings.put(session, "leading.top_n", 1)
    session.commit()
    leading.judge(context, Market.KR, start=T0)

    assert _sectors(session) == [(T0, one, 1, "new", 1), (T1, one, 1, "keep", 2)]
    assert {row[:2] for row in _stocks(session)} == {(T1, one)}


def test_judge_start_uses_previous_judgeable_day(context: JobContext, session: Session) -> None:
    _index(session, 63)
    one = _group(session, "조선")
    for day in (T0, T1, T2):
        _values(session, one, day, 10, 10)
    session.commit()
    leading.judge(context, Market.KR)

    result = leading.judge(context, Market.KR, start=T2)

    assert result.row_count == 1
    assert [row[3:] for row in _sectors(session)] == [("new", 1), ("keep", 2), ("keep", 3)]


def test_judge_start_continues_from_last_stored_day_after_groups_change(
    context: JobContext, session: Session
) -> None:
    """그룹을 끄거나 켜서 판정 가능한 날이 달라져도, 연속 일수는 저장된 마지막 판정일에서 잇는다."""
    _index(session, 64)
    t3 = DATES[63]
    one, two, three = (_group(session, name) for name in ("조선", "방산", "원자력"))
    for day in (T0, T1, T2, t3):
        _values(session, one, day, 10, 10)
    for group_id in (two, three):
        _values(session, group_id, T0, -1, -1)
        _values(session, group_id, T2, -1, -1)
    session.commit()
    leading.judge(context, Market.KR, start=T0)
    # T1은 3개 중 1개만 값이 있어 판정하지 않았다
    stored = [(T0, one, 1, "new", 1), (T2, one, 1, "keep", 2)]
    assert _sectors(session)[:2] == stored

    # 값이 없던 그룹을 끄면 T1이 지금 구성으로는 판정 가능한 날이 된다(저장된 행은 없다)
    for group_id in (two, three):
        session.get_one(models.SectorGroup, group_id).is_active = False
    session.commit()
    leading.judge(context, Market.KR, start=T2)
    assert _sectors(session) == [*stored, (t3, one, 1, "keep", 3)]

    # 다시 켜면 T1과 t3이 판정 가능한 날에서 빠진다. 정기 판정도 저장된 마지막 날(t3)에서 잇는다
    for group_id in (two, three):
        session.get_one(models.SectorGroup, group_id).is_active = True
    t4 = DATES[64]
    _bars(
        session, session.scalar(select(models.Symbol.id).where(models.Symbol.code == "KOSPI")), [t4]
    )
    for group_id in (one, two, three):
        _values(session, group_id, t4, 10, 10)
    session.commit()
    leading.judge(context, Market.KR)
    assert [row for row in _sectors(session) if row[1] == one][-1] == (t4, one, 1, "keep", 4)


def test_judge_etf_group_stocks_from_daily_bars(context: JobContext, session: Session) -> None:
    _index(session, 61, Market.US)
    tech = _group(session, "기술", ETF, Market.US)
    _values(session, tech, T0, 10, 10, count=None)  # ETF 그룹은 구성 종목 수를 보지 않는다
    days = DATES[40:61]  # T0까지 21일
    rising = [100.0] * 20 + [110.0]
    codes = ("AAA", "BBB", "CCC", "DDD", "EEE")
    ids = [_symbol(session, code, Market.US) for code in codes]
    _bars(session, ids[0], days, rising, volume=10)  # 거래대금이 없으면 종가 × 거래량
    _bars(session, ids[1], days, rising, volume=10, trade_value=5000)
    _bars(session, ids[2], days, [100.0] * 20 + [90.0], volume=999)  # 수익률이 0 이하
    _bars(session, ids[3], days[:-1], rising[:-1], volume=999)  # 그 날짜의 일봉이 없음
    _bars(session, ids[4], days[1:], rising[1:], volume=999)  # 일봉이 모자람
    for symbol_id in ids:
        session.add(models.SectorMember(group_id=tech, symbol_id=symbol_id))
    session.commit()

    leading.judge(context, Market.US)

    assert _sectors(session, Market.US) == [(T0, tech, 1, "new", 1)]
    rows = _stocks(session, Market.US)
    assert [row[2:4] for row in rows] == [(1, ids[1]), (2, ids[0])]
    assert [row[5] for row in rows] == [5000, 1100]
    assert rows[0][4] == pytest.approx(10.0)


# --- 당일 강세 섹터 ---


def _strong(
    session: Session,
    name: str,
    change: float,
    date: dt.date = T0,
    kind: str = THEME,
    count: int | None = 5,
    periods: tuple[int, ...] = (20, 60),
    **group: object,
) -> int:
    """일간 등락률이 `change`인 그룹을 만든다. 기간 수익률은 `periods`의 것만 넣는다."""
    group_id = _group(session, name, kind, **group)
    for days in periods:
        session.add(models.SectorReturn(group_id=group_id, date=date, days=days, return_pct=1.0))
    session.add(
        models.SectorDaily(group_id=group_id, date=date, change_pct=change, member_count=count)
    )
    session.flush()
    return group_id


def _leading_row(session: Session, group_id: int, status: str, date: dt.date = T0) -> None:
    session.add(
        models.LeadingSectorDaily(
            market=Market.KR,
            date=date,
            group_id=group_id,
            rank=None if status == EXIT else 1,
            score=None,
            status=status,
            streak_days=1,
        )
    )
    session.flush()


def test_strong_sectors_top_n_by_daily_change(session: Session) -> None:
    changes = [3.8, 6.2, -1.0, 4.1, 4.1, 0.5, 2.0]
    ids = [_strong(session, f"그룹{index}", change) for index, change in enumerate(changes)]
    _leading_row(session, ids[3], KEEP)
    _leading_row(session, ids[0], EXIT)  # 이탈한 그룹은 주도 섹터가 아니다

    found = leading.strong_sectors(session, Market.KR, T0)

    # 등락률이 같으면 id순이고 상위 5개다
    assert found == [
        leading.StrongSector(ids[1], "그룹1", 6.2, False),
        leading.StrongSector(ids[3], "그룹3", 4.1, True),
        leading.StrongSector(ids[4], "그룹4", 4.1, False),
        leading.StrongSector(ids[0], "그룹0", 3.8, False),
        leading.StrongSector(ids[6], "그룹6", 2.0, False),
    ]
    settings.put(session, "strong.top_n", 2)
    assert [row.name for row in leading.strong_sectors(session, Market.KR, T0)] == [
        "그룹1",
        "그룹3",
    ]


def test_strong_sectors_lists_only_risen_groups(session: Session) -> None:
    risen = _strong(session, "조선", 0.1)
    _strong(session, "보합", 0.0)
    _strong(session, "하락", -2.5)

    # 내린 날에도 덜 내린 그룹으로 상위 개수를 채우지 않는다
    assert leading.strong_sectors(session, Market.KR, T0) == [
        leading.StrongSector(risen, "조선", 0.1, False)
    ]
    session.execute(
        update(models.SectorDaily)
        .where(models.SectorDaily.group_id == risen)
        .values(change_pct=-0.1)
    )
    assert leading.strong_sectors(session, Market.KR, T0) == []


def test_strong_sectors_targets_match_judgement(session: Session) -> None:
    """판정 대상이 아닌 그룹은 등락률이 높아도 빠진다."""
    kept = _strong(session, "조선", 1.0)
    _strong(session, "종목 부족", 9.0, count=2)  # 테마 3종목 미만
    _strong(session, "종목 수 모름", 9.0, count=None)
    _strong(session, "꺼짐", 9.0, is_active=False)
    _strong(session, "수익률 부족", 9.0, periods=(20,))  # 60일 수익률이 없다
    _strong(session, "Energy", 9.0, market=Market.US)
    etf = _strong(session, "반도체 ETF", 0.5, kind=ETF, count=None)  # 테마만 종목 수를 본다

    found = leading.strong_sectors(session, Market.KR, T0)

    assert [(row.group_id, row.change_pct) for row in found] == [(kept, 1.0), (etf, 0.5)]
    assert [row.name for row in leading.strong_sectors(session, Market.US, T0)] == ["Energy"]


def test_strong_sectors_uses_values_of_that_day_only(session: Session) -> None:
    today = _strong(session, "조선", 2.0)
    before = _strong(session, "방산", 7.0, date=DATES[59])
    _leading_row(session, before, NEW, DATES[59])
    # 기간 수익률은 있지만 그 날짜의 일간 값이 없는 그룹
    silent = _group(session, "게임", ETF)
    _values(session, silent, T0, 5, 5, count=None)
    session.flush()

    assert leading.strong_sectors(session, Market.KR, T0) == [
        leading.StrongSector(today, "조선", 2.0, False)
    ]
    assert leading.strong_sectors(session, Market.KR, DATES[59]) == [
        leading.StrongSector(before, "방산", 7.0, True)
    ]
    assert leading.strong_sectors(session, Market.KR, T1) == []


def test_is_target_follows_min_members() -> None:
    assert leading.is_target(_row(1, 1, 1, THEME, 3), RULES)
    assert not leading.is_target(_row(1, 1, 1, THEME, 2), RULES)
    assert not leading.is_target(_row(1, 1, 1, THEME, None), RULES)
    assert leading.is_target(_row(1, 1, 1, ETF, None), RULES)
    assert leading.is_target(_row(1, 1, 1, THEME, 2), _rules(min_members=2))


# --- 전체 순위 ---


def _members(session: Session, group_id: int, symbol_ids: list[int]) -> None:
    for symbol_id in symbol_ids:
        session.add(models.SectorMember(group_id=group_id, symbol_id=symbol_id))


def _ranked(found: leading.Ranking) -> dict[str, tuple[float | None, int | None, bool, str]]:
    """이름별 (점수, 순위, 선정, 사유)."""
    return {row.name: (row.score, row.rank, row.selected, row.reason) for row in found.rows}


def test_ranking_spec_example(session: Session) -> None:
    """DG04 2절의 예시. 지수는 20일 +3%, 60일 +8%다."""
    closes = [100.0] * 40 + [108 / 1.03] * 20 + [108.0]
    _bars(session, _symbol(session, "KOSPI", kind=SymbolKind.INDEX), DATES[:61], closes)
    values = {"조선": (18, 45), "방산": (12, 30), "원자력": (9, 10), "은행": (1, 12)}
    ids = {name: _group(session, name) for name in [*values, "2차전지"]}
    for name, (r20, r60) in values.items():
        _values(session, ids[name], T0, r20, r60)
    _values(session, ids["2차전지"], T0, 6, -4)
    session.flush()

    found = leading.ranking(session, Market.KR)

    assert (found.day, found.judgeable, found.skip_note) == (T0, True, "")
    assert found.periods == (20, 60)
    assert found.index_returns == pytest.approx((3.0, 8.0))
    assert _ranked(found) == {
        "조선": (100.0, 1, True, ""),
        "방산": (75.0, 2, True, ""),
        "원자력": (37.5, 3, True, ""),
        "은행": (25.0, None, False, "20일이 지수보다 낮음"),
        "2차전지": (12.5, None, False, "60일이 0 이하"),
    }
    first = found.rows[0]
    assert (first.group_id, first.kind, first.returns, first.change_pct) == (
        ids["조선"],
        THEME,
        (18.0, 45.0),
        0.0,
    )
    assert _sectors(session) == []  # 저장하지 않는다


def test_ranking_reasons_in_judgement_order(session: Session) -> None:
    """사유 여섯 가지. 여러 단계에 걸리는 그룹은 앞선 단계의 사유만 적는다."""
    _index(session, 61)
    for key, value in (("top_n", 1), ("keep_rank", 1), ("candidate_count", 3)):
        settings.put(session, f"leading.{key}", value)
    ship, parts = _group(session, "조선"), _group(session, "조선기자재")
    _values(session, ship, T0, 50, 50)
    _values(session, parts, T0, 40, 40)
    symbols = [_symbol(session, f"00000{n}") for n in range(1, 6)]
    _members(session, ship, symbols)
    _members(session, parts, symbols[3:] + [_symbol(session, "000009")])  # 3종목 중 2종목
    _values(session, _group(session, "방산"), T0, 30, 30)
    _values(session, _group(session, "원자력"), T0, 20, 20)
    _values(session, _group(session, "은행"), T0, -1, 60)
    _values(session, _group(session, "작은 테마"), T0, -5, -5, count=2)  # 자격에도 걸린다
    half = _group(session, "값 부족")
    session.add(models.SectorReturn(group_id=half, date=T0, days=20, return_pct=7.0))
    off = _group(session, "꺼진 테마", is_active=False)
    _values(session, off, T0, 90, 90)
    session.flush()

    found = leading.ranking(session, Market.KR)

    assert found.judgeable
    assert _ranked(found) == {
        "조선": (87.5, 1, True, ""),
        "조선기자재": (62.5, None, False, "조선과 겹침 (67%)"),
        "방산": (37.5, 2, False, "순위 밖 (2위)"),
        "원자력": (12.5, None, False, "후보 밖"),
        "은행": (50.0, None, False, "20일이 0 이하"),
        "작은 테마": (None, None, False, "구성 종목 2개 (기준 3개)"),
        "값 부족": (None, None, False, "수익률 없음"),
    }
    # 점수순이고 점수 없는 그룹은 이름순으로 뒤다. 꺼진 그룹은 없다
    assert [row.name for row in found.rows] == [
        "조선",
        "조선기자재",
        "은행",
        "방산",
        "원자력",
        "값 부족",
        "작은 테마",
    ]
    assert {row.name: row.returns for row in found.rows}["값 부족"] == (7.0, None)


def test_ranking_previous_leader_keeps_until_keep_rank(session: Session) -> None:
    """전 거래일 주도 섹터는 8위까지 남고, 새 그룹은 5위까지다."""
    _index(session, 62)
    ids = [_group(session, f"그룹{n}") for n in range(1, 10)]
    for n, group_id in enumerate(ids, start=1):
        _values(session, group_id, T0, 100 - n, 100 - n)
        _values(session, group_id, T1, 100 - n, 100 - n)
    _leading_row(session, ids[7], KEEP)  # 8위 그룹이 T0의 주도 섹터다
    _leading_row(session, ids[8], EXIT)  # 이탈한 그룹은 전 거래일 주도 섹터가 아니다

    ranked = _ranked(leading.ranking(session, Market.KR))

    assert [name for name, row in ranked.items() if row[2]] == [
        *(f"그룹{n}" for n in range(1, 6)),
        "그룹8",
    ]
    assert ranked["그룹6"][1:] == (6, False, "순위 밖 (6위)")
    assert ranked["그룹8"][1:] == (8, True, "")
    assert ranked["그룹9"][1:] == (9, False, "순위 밖 (9위)")


def test_ranking_overlap_keeps_previous_leader_first(session: Session) -> None:
    _index(session, 62)
    chips, ai = _group(session, "반도체"), _group(session, "AI")
    for day in (T0, T1):
        _values(session, chips, day, 10, 10)
        _values(session, ai, day, 20, 20)
    symbols = [_symbol(session, "000001"), _symbol(session, "000002")]
    _members(session, chips, symbols)
    _members(session, ai, symbols)
    _leading_row(session, chips, NEW)

    ranked = _ranked(leading.ranking(session, Market.KR))

    # 점수가 낮아도 전 거래일 주도 섹터가 남는다. 받침 없는 이름에는 `와`를 붙인다
    assert ranked == {
        "AI": (100.0, None, False, "반도체와 겹침 (100%)"),
        "반도체": (0.0, 1, True, ""),
    }


def test_ranking_unjudgeable_day_has_values_only(session: Session) -> None:
    _index(session, 62)
    ids = [_group(session, name) for name in ("조선", "방산", "원자력")]
    for group_id in ids:
        _values(session, group_id, T0, 10, 10)
    _values(session, ids[0], T1, 12, 34)  # 3개 중 1개만 값이 있다
    session.flush()

    found = leading.ranking(session, Market.KR)

    assert (found.day, found.judgeable) == (T1, False)
    assert found.skip_note == f"판정 안 함: KR {T1:%y/%m/%d} (값 있는 그룹 1/3)"
    assert found.index_returns == (0.0, 0.0)
    assert [(row.name, row.returns, row.change_pct) for row in found.rows] == [
        ("방산", (None, None), None),
        ("원자력", (None, None), None),
        ("조선", (12.0, 34.0), 0.0),
    ]
    assert all(row == (None, None, False, "") for row in _ranked(found).values())


def test_ranking_without_index_bars(session: Session) -> None:
    _values(session, _group(session, "조선"), T0, 10, 10)
    session.flush()

    found = leading.ranking(session, Market.KR)

    assert (found.day, found.judgeable, found.index_returns) == (None, False, None)
    assert found.skip_note == "판정 안 함: KR (지수 일봉 없음)"
    assert [(row.name, row.returns, row.change_pct, row.reason) for row in found.rows] == [
        ("조선", (None, None), None, "")
    ]
    assert leading.ranking(session, Market.US).rows == []


def test_ranking_matches_judge_and_follows_current_rules(
    context: JobContext, session: Session
) -> None:
    _index(session, 62)
    ids = [_group(session, name) for name in ("조선", "방산", "원자력")]
    for day in (T0, T1):
        for group_id, value in zip(ids, (30, 20, -1), strict=True):
            _values(session, group_id, day, value, value)
    session.commit()
    leading.judge(context, Market.KR)
    stored = _sectors(session)

    found = leading.ranking(session, Market.KR)

    # 같은 날 `judge`가 뽑은 것과 같다
    assert [(T1, row.group_id, row.rank) for row in found.rows if row.selected] == [
        row[:3] for row in stored if row[0] == T1
    ]

    # 기준을 바꾸면 전체 순위만 바뀌고 저장된 판정은 그대로다(유지 여유도 1위까지로 줄였다)
    settings.put(session, "leading.top_n", 1)
    settings.put(session, "leading.keep_rank", 1)
    session.commit()
    assert _ranked(leading.ranking(session, Market.KR)) == {
        "조선": (100.0, 1, True, ""),
        "방산": (50.0, 2, False, "순위 밖 (2위)"),
        "원자력": (0.0, None, False, "20일이 0 이하"),
    }
    assert _sectors(session) == stored
