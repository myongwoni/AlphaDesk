import dataclasses
import datetime as dt
import logging

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from alpha_desk import models, routing, settings
from alpha_desk.collectors import JobContext, sectors
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    AuthError,
    ErrorKind,
    FormatChangedError,
    Market,
    SectorGroupKind,
    SectorGroupRef,
    SectorMember,
    SectorSnapshot,
    SymbolKind,
    TemporaryError,
)

NOW = dt.datetime(2026, 12, 30, 9, 0, tzinfo=dt.UTC)  # 한국시간 수요일 18:00
START = dt.date(2026, 1, 1)  # 시험용 일봉의 첫 날짜. 하루씩 이어 붙인다
LAST = dt.date(2026, 12, 30)  # 테마 시험에서 지수의 마지막 일봉 날짜


class FakeSectorSource:
    """정해 둔 테마 목록과 값, 오류를 돌려주고 받은 호출을 적어 두는 가짜 어댑터."""

    name = "kiwoom"

    def __init__(self, groups: list[SectorGroupRef] | None = None, available: bool = True) -> None:
        self.groups = groups or []
        # `(코드, 기간)`의 값. 없으면 빈 테마(`None`)다
        self.snapshots: dict[tuple[str, int], SectorSnapshot] = {}
        self.errors: dict[str, Exception] = {}  # 코드별 오류. 목록의 오류는 `list`에 둔다
        self.calls: list[tuple[str, int, bool]] = []
        self.list_calls = 0
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        return None

    def sector_groups(self, group_kind: SectorGroupKind) -> list[SectorGroupRef]:
        assert group_kind == SectorGroupKind.THEME
        self.list_calls += 1
        if "list" in self.errors:
            raise self.errors["list"]
        return self.groups

    def sector_snapshot(
        self, group_code: str, days: int, *, members: bool = True
    ) -> SectorSnapshot | None:
        self.calls.append((group_code, days, members))
        if group_code in self.errors:
            raise self.errors[group_code]
        snapshot = self.snapshots.get((group_code, days))
        if snapshot is None or members:
            return snapshot
        return dataclasses.replace(snapshot, members=())

    def put(
        self,
        code: str,
        members: list[SectorMember],
        change_pct: float = 1.5,
        return_20: float = 12.0,
        return_60: float = 30.0,
    ) -> None:
        """테마 하나의 20일·60일 값을 정한다."""
        self.snapshots[(code, 20)] = SectorSnapshot(
            code=code, change_pct=change_pct, return_pct=return_20, members=tuple(members)
        )
        self.snapshots[(code, 60)] = SectorSnapshot(
            code=code, change_pct=change_pct, return_pct=return_60, members=tuple(members)
        )


def _member(
    code: str, name: str | None = None, return_pct: float = 5.0, trade_value: int | None = 1_000
) -> SectorMember:
    return SectorMember(
        code=code, name=name or code, change_pct=0.5, return_pct=return_pct, trade_value=trade_value
    )


def _temporary(cause: str) -> TemporaryError:
    return TemporaryError("kiwoom", "테마 조회", cause)


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config=config, session_factory=create_session_factory(engine))


def _register(monkeypatch: pytest.MonkeyPatch, config: Config, fake: FakeSectorSource) -> None:
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", [lambda _config: fake])
    routing.register_adapters(config)


def _add_symbol(
    session: Session,
    code: str,
    market: Market = Market.KR,
    kind: SymbolKind = SymbolKind.STOCK,
    **values: object,
) -> int:
    values = {"name": code, **values}
    currency = "KRW" if market == Market.KR else "USD"
    symbol = models.Symbol(market=market, code=code, kind=kind, currency=currency, **values)
    session.add(symbol)
    session.commit()
    return symbol.id


def _add_bars(
    session: Session,
    symbol_id: int,
    closes: list[float],
    start: dt.date = START,
    trade_value: int | None = None,
) -> None:
    """`start`부터 하루씩 이어지는 일봉을 넣는다."""
    for offset, close in enumerate(closes):
        session.add(
            models.PriceDaily(
                symbol_id=symbol_id,
                date=start + dt.timedelta(days=offset),
                open=close,
                high=close,
                low=close,
                close=close,
                volume=10,
                trade_value=trade_value,
            )
        )
    session.commit()


def _add_index(
    session: Session, market: Market = Market.KR, days: int = 1, start: dt.date = LAST
) -> int:
    """기준 지수와 그 일봉을 넣는다."""
    code = "KOSPI" if market == Market.KR else "SPX"
    symbol_id = _add_symbol(session, code, market, SymbolKind.INDEX)
    _add_bars(session, symbol_id, [100.0] * days, start)
    return symbol_id


def _add_group(
    session: Session,
    name: str,
    kind: SectorGroupKind,
    market: Market = Market.US,
    member_ids: tuple[int, ...] = (),
    **values: object,
) -> int:
    group = models.SectorGroup(market=market, kind=kind, name=name, **values)
    session.add(group)
    session.flush()
    for symbol_id in member_ids:
        session.add(models.SectorMember(group_id=group.id, symbol_id=symbol_id))
    session.commit()
    return group.id


def _group(session: Session, code: str) -> models.SectorGroup:
    session.expire_all()
    return session.scalars(
        select(models.SectorGroup).where(models.SectorGroup.source_code == code)
    ).one()


def _members(session: Session, group_id: int) -> dict[str, tuple[float | None, int | None]]:
    """그룹의 구성 종목. 코드별 `(수익률, 거래대금)`이다."""
    session.expire_all()
    rows = session.execute(
        select(models.Symbol.code, models.SectorMember.return_pct, models.SectorMember.trade_value)
        .join(models.Symbol, models.Symbol.id == models.SectorMember.symbol_id)
        .where(models.SectorMember.group_id == group_id)
    )
    return {code: (return_pct, trade_value) for code, return_pct, trade_value in rows}


def _daily(session: Session, group_id: int) -> dict[dt.date, models.SectorDaily]:
    session.expire_all()
    rows = session.scalars(
        select(models.SectorDaily).where(models.SectorDaily.group_id == group_id)
    )
    return {row.date: row for row in rows}


def _returns(session: Session, group_id: int) -> dict[tuple[dt.date, int], float]:
    session.expire_all()
    rows = session.scalars(
        select(models.SectorReturn).where(models.SectorReturn.group_id == group_id)
    )
    return {(row.date, row.days): row.return_pct for row in rows}


def _count(session: Session, model: type[models.Base]) -> int:
    session.expire_all()
    return session.scalar(select(func.count()).select_from(model)) or 0


def _day(offset: int) -> dt.date:
    return START + dt.timedelta(days=offset)


# ---- 테마 ----


def test_collect_stores_theme_values_and_members(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put(
        "030",
        [_member("010140", "삼성중공업", 8.0, 3_000), _member("329180", "HD현대중공업", -2.5, 500)],
        change_pct=-1.25,
        return_20=12.5,
        return_60=-4.0,
    )
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert (result.row_count, result.failed_targets, result.adapters) == (1, (), ("kiwoom",))
    group = _group(session, "030")
    assert (group.market, group.kind, group.name, group.is_active) == ("KR", "theme", "조선", True)
    daily = _daily(session, group.id)[LAST]
    assert (daily.change_pct, daily.trade_value, daily.member_count) == (-1.25, 3_500, 2)
    assert _returns(session, group.id) == {(LAST, 20): 12.5, (LAST, 60): -4.0}
    assert _members(session, group.id) == {"010140": (8.0, 3_000), "329180": (-2.5, 500)}


def test_collect_calls_each_period_once_per_theme(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    fake = FakeSectorSource(
        [SectorGroupRef(code="030", name="조선"), SectorGroupRef(code="155", name="원자력발전")]
    )
    fake.put("030", [_member("010140")])
    fake.put("155", [_member("034020")])
    _register(monkeypatch, config, fake)

    sectors.collect(context, Market.KR, NOW)

    # 첫 기간만 구성 종목까지 받는다
    assert fake.list_calls == 1
    assert fake.calls == [
        ("030", 20, True),
        ("030", 60, False),
        ("155", 20, True),
        ("155", 60, False),
    ]


def test_collect_uses_periods_setting(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    settings.put(session, "leading.periods", [60, 20, 5])
    session.commit()
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("010140", return_pct=9.0)])
    fake.snapshots[("030", 5)] = SectorSnapshot(code="030", change_pct=1.5, return_pct=2.0)
    _register(monkeypatch, config, fake)

    sectors.collect(context, Market.KR, NOW)

    assert fake.calls == [("030", 60, True), ("030", 20, False), ("030", 5, False)]
    group_id = _group(session, "030").id
    assert _returns(session, group_id) == {(LAST, 60): 30.0, (LAST, 20): 12.0, (LAST, 5): 2.0}


def test_collect_renames_theme_and_adds_new_one(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    old_id = _add_group(session, "조선", SectorGroupKind.THEME, Market.KR, source_code="030")
    fake = FakeSectorSource(
        [
            SectorGroupRef(code="030", name="조선·해양"),
            SectorGroupRef(code="155", name="원자력발전"),
        ]
    )
    fake.put("030", [_member("010140")])
    fake.put("155", [_member("034020")])
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert (result.row_count, result.failed_targets) == (2, ())
    renamed = _group(session, "030")
    assert (renamed.id, renamed.name) == (old_id, "조선·해양")
    assert _group(session, "155").is_active
    assert _count(session, models.SectorGroup) == 2


def test_collect_leaves_theme_missing_from_list(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    symbol_id = _add_symbol(session, "010140")
    gone_id = _add_group(
        session, "태블릿", SectorGroupKind.THEME, Market.KR, (symbol_id,), source_code="900"
    )
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("010140")])
    fake.put("900", [_member("999999")])
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert (result.row_count, result.failed_targets) == (1, ())
    assert [code for code, _, _ in fake.calls] == ["030", "030"]
    gone = _group(session, "900")
    assert (gone.name, gone.is_active) == ("태블릿", True)
    assert set(_members(session, gone_id)) == {"010140"}
    assert _daily(session, gone_id) == {}


def test_collect_fetches_inactive_theme(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    group_id = _add_group(
        session, "여름", SectorGroupKind.THEME, Market.KR, source_code="030", is_active=False
    )
    fake = FakeSectorSource([SectorGroupRef(code="030", name="여름")])
    fake.put("030", [_member("010140")])
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert result.row_count == 1
    assert list(_daily(session, group_id)) == [LAST]
    assert not _group(session, "030").is_active  # 꺼진 채로 둔다


def test_collect_replaces_members(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("010140", return_pct=8.0), _member("329180", return_pct=1.0)])
    _register(monkeypatch, config, fake)
    sectors.collect(context, Market.KR, NOW)

    # 한 종목이 빠지고, 한 종목이 들어오고, 남은 종목의 값이 바뀐다
    fake.put(
        "030",
        [_member("010140", return_pct=9.5, trade_value=7_000), _member("042660", return_pct=3.0)],
    )
    result = sectors.collect(context, Market.KR, NOW)

    assert result.row_count == 1
    group_id = _group(session, "030").id
    assert _members(session, group_id) == {"010140": (9.5, 7_000), "042660": (3.0, 1_000)}
    daily = _daily(session, group_id)[LAST]
    assert (daily.trade_value, daily.member_count) == (8_000, 2)
    # 빠진 종목은 구성에서만 지우고 `symbol`에는 남긴다
    assert _count(session, models.Symbol) == 4  # 지수와 종목 셋


def test_collect_registers_members_as_non_watch_symbols(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    watch_id = _add_symbol(session, "005930", name="내 삼성전자", is_watch=True)
    plain_id = _add_symbol(session, "000660", name="하이닉스")
    fake = FakeSectorSource([SectorGroupRef(code="030", name="반도체")])
    fake.put(
        "030",
        [
            _member("005930", "삼성전자"),
            _member("000660", "SK하이닉스"),
            _member("0015G0", "그린광학"),
            _member("0015G0", "겹친 줄"),  # 같은 코드는 먼저 온 것만 쓴다
        ],
    )
    _register(monkeypatch, config, fake)

    sectors.collect(context, Market.KR, NOW)

    session.expire_all()
    created = session.scalars(select(models.Symbol).where(models.Symbol.code == "0015G0")).one()
    assert (created.market, created.kind, created.currency) == ("KR", "stock", "KRW")
    assert (created.name, created.is_watch, created.is_active) == ("그린광학", False, True)
    # 관심종목의 이름은 지키고, 관심종목이 아닌 종목의 이름은 고친다
    watch = session.get_one(models.Symbol, watch_id)
    assert (watch.name, watch.is_watch) == ("내 삼성전자", True)
    assert session.get_one(models.Symbol, plain_id).name == "SK하이닉스"
    group_id = _group(session, "030").id
    assert set(_members(session, group_id)) == {"005930", "000660", "0015G0"}
    assert _daily(session, group_id)[LAST].member_count == 3


def test_collect_sums_only_known_trade_values(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("010140", trade_value=None)])
    _register(monkeypatch, config, fake)

    sectors.collect(context, Market.KR, NOW)

    group_id = _group(session, "030").id
    assert _daily(session, group_id)[LAST].trade_value is None
    assert _members(session, group_id) == {"010140": (5.0, None)}


def test_collect_skips_blank_theme_and_keeps_members(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    symbol_id = _add_symbol(session, "010140")
    blank_id = _add_group(
        session, "구제역", SectorGroupKind.THEME, Market.KR, (symbol_id,), source_code="279"
    )
    fake = FakeSectorSource(
        [SectorGroupRef(code="279", name="구제역"), SectorGroupRef(code="030", name="조선")]
    )
    fake.put("030", [_member("329180")])
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    # 빈 테마는 실패가 아니고, 나머지 기간을 부르지 않는다
    assert (result.row_count, result.failed_targets, result.error_kind) == (1, (), None)
    assert fake.calls == [("279", 20, True), ("030", 20, True), ("030", 60, False)]
    assert set(_members(session, blank_id)) == {"010140"}
    assert _daily(session, blank_id) == {}
    assert _returns(session, blank_id) == {}


def test_collect_stores_first_period_when_later_period_is_blank(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("010140")])
    del fake.snapshots[("030", 60)]
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert (result.row_count, result.failed_targets) == (1, ())
    assert _returns(session, _group(session, "030").id) == {(LAST, 20): 12.0}


def test_collect_continues_after_theme_failure(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    symbol_id = _add_symbol(session, "010140")
    failed_id = _add_group(
        session, "조선", SectorGroupKind.THEME, Market.KR, (symbol_id,), source_code="030"
    )
    fake = FakeSectorSource(
        [SectorGroupRef(code="030", name="조선"), SectorGroupRef(code="155", name="원자력발전")]
    )
    fake.put("030", [_member("329180")])
    fake.put("155", [_member("034020")])
    fake.errors["030"] = FormatChangedError(
        "kiwoom", "테마 조회", "stk_cd 없음", raw_response='{"a": 1}'
    )
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert (result.row_count, result.failed_targets) == (1, ("KR:theme:030",))
    assert (result.error_kind, result.raw_response) == (ErrorKind.FORMAT_CHANGED, '{"a": 1}')
    assert [(change.adapter, change.cause) for change in result.format_changes] == [
        ("kiwoom", "stk_cd 없음")
    ]
    # 실패한 테마의 구성은 그대로다
    assert set(_members(session, failed_id)) == {"010140"}
    assert _daily(session, failed_id) == {}
    assert list(_daily(session, _group(session, "155").id)) == [LAST]


def test_collect_rolls_back_theme_when_later_period_fails(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("010140")])
    _register(monkeypatch, config, fake)
    original = fake.sector_snapshot

    def fail_second(group_code: str, days: int, *, members: bool = True) -> SectorSnapshot | None:
        if days == 60:
            raise _temporary("HTTP 500")
        return original(group_code, days, members=members)

    monkeypatch.setattr(fake, "sector_snapshot", fail_second)

    result = sectors.collect(context, Market.KR, NOW)

    assert (result.row_count, result.failed_targets) == (0, ("KR:theme:030",))
    assert result.error_kind == ErrorKind.TEMPORARY
    assert _count(session, models.SectorDaily) == 0
    assert _count(session, models.SectorReturn) == 0
    assert _count(session, models.SectorMember) == 0


@pytest.mark.parametrize(
    "error",
    [_temporary("HTTP 429"), AuthError("kiwoom", "테마 조회", "토큰 발급 실패")],
    ids=["429", "auth"],
)
def test_collect_stops_when_adapter_is_blocked(
    context: JobContext,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    error: Exception,
) -> None:
    _add_index(session)
    codes = ["030", "155", "200", "300"]
    fake = FakeSectorSource([SectorGroupRef(code=code, name=f"테마{code}") for code in codes])
    for code in codes:
        fake.put(code, [_member("010140")])
    fake.errors["155"] = error
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert result.row_count == 1
    assert result.failed_targets == ("KR:theme:155", "KR:theme:남은 2개")
    assert [code for code, _, _ in fake.calls] == ["030", "030", "155"]
    assert _daily(session, _group(session, "200").id) == {}


def test_collect_blocked_on_last_theme_has_no_remaining_target(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.errors["030"] = _temporary("HTTP 429")
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert result.failed_targets == ("KR:theme:030",)


def test_collect_temporary_error_does_not_stop(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    fake = FakeSectorSource(
        [SectorGroupRef(code="030", name="조선"), SectorGroupRef(code="155", name="원자력발전")]
    )
    fake.put("155", [_member("034020")])
    fake.errors["030"] = _temporary("HTTP 500")
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert (result.row_count, result.failed_targets) == (1, ("KR:theme:030",))


def test_collect_twice_keeps_row_counts(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    fake = FakeSectorSource(
        [SectorGroupRef(code="030", name="조선"), SectorGroupRef(code="155", name="원자력발전")]
    )
    fake.put("030", [_member("010140"), _member("329180")])
    fake.put("155", [_member("034020"), _member("010140")])
    _register(monkeypatch, config, fake)
    sectors.collect(context, Market.KR, NOW)
    tables = (
        models.SectorGroup,
        models.SectorMember,
        models.SectorDaily,
        models.SectorReturn,
        models.Symbol,
    )
    before = [_count(session, model) for model in tables]

    fake.put("030", [_member("010140"), _member("329180")], change_pct=-3.0)
    result = sectors.collect(context, Market.KR, NOW)

    assert result.row_count == 2
    assert before == [2, 4, 2, 4, 4]
    assert [_count(session, model) for model in tables] == before
    # 같은 날짜의 값은 덮어쓴다
    assert _daily(session, _group(session, "030").id)[LAST].change_pct == -3.0


@pytest.mark.parametrize(
    ("now", "index_day", "collected"),
    [
        # 수요일 07:59. 받는 값은 화요일 치다
        (dt.datetime(2026, 12, 29, 22, 59, tzinfo=dt.UTC), dt.date(2026, 12, 29), True),
        (dt.datetime(2026, 12, 29, 23, 0, tzinfo=dt.UTC), dt.date(2026, 12, 29), False),  # 08:00
        (dt.datetime(2026, 12, 30, 6, 59, tzinfo=dt.UTC), LAST, False),  # 수요일 15:59
        (dt.datetime(2026, 12, 30, 7, 0, tzinfo=dt.UTC), LAST, True),  # 수요일 16:00
        (dt.datetime(2026, 12, 26, 3, 0, tzinfo=dt.UTC), dt.date(2026, 12, 25), True),  # 토 12:00
        # 월요일 08:30(UTC는 일요일)
        (dt.datetime(2026, 12, 27, 23, 30, tzinfo=dt.UTC), dt.date(2026, 12, 25), False),
    ],
)
def test_collect_skips_themes_during_market_hours(
    context: JobContext,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    now: dt.datetime,
    index_day: dt.date,
    collected: bool,
) -> None:
    _add_index(session, start=index_day)
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("010140")])
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, now)

    # 장중에 건너뛰는 것은 실패가 아니고 문구도 남기지 않는다
    assert (result.row_count, result.failed_targets, result.notes) == (int(collected), (), ())
    assert fake.list_calls == int(collected)
    assert _count(session, models.SectorDaily) == int(collected)


@pytest.mark.parametrize(
    ("now", "index_day"),
    [
        (NOW, LAST),  # 수요일 18:00, 그날 일봉
        (dt.datetime(2026, 12, 26, 3, 0, tzinfo=dt.UTC), dt.date(2026, 12, 25)),  # 토요일 12:00
        (dt.datetime(2026, 12, 27, 3, 0, tzinfo=dt.UTC), dt.date(2026, 12, 25)),  # 일요일 12:00
        (dt.datetime(2026, 12, 29, 16, 0, tzinfo=dt.UTC), dt.date(2026, 12, 29)),  # 수요일 01:00
        (dt.datetime(2026, 12, 27, 16, 0, tzinfo=dt.UTC), dt.date(2026, 12, 25)),  # 월요일 01:00
        (dt.datetime(2026, 12, 27, 22, 0, tzinfo=dt.UTC), dt.date(2026, 12, 25)),  # 월요일 07:00
    ],
)
def test_collect_stores_themes_when_index_bar_is_expected_day(
    context: JobContext,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    now: dt.datetime,
    index_day: dt.date,
) -> None:
    _add_index(session, start=index_day)
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("010140")])
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, now)

    assert (result.row_count, result.failed_targets, result.notes) == (1, (), ())
    assert list(_daily(session, _group(session, "030").id)) == [index_day]


@pytest.mark.parametrize(
    ("now", "index_day", "expected"),
    [
        (NOW, dt.date(2026, 12, 29), "26/12/30"),  # 휴장일이거나 지수 일봉이 아직 어제 치다
        # 수요일 01:00인데 지수 일봉이 월요일 치다
        (dt.datetime(2026, 12, 29, 16, 0, tzinfo=dt.UTC), dt.date(2026, 12, 28), "26/12/29"),
        # 토요일 12:00인데 지수 일봉이 목요일 치다
        (dt.datetime(2026, 12, 26, 3, 0, tzinfo=dt.UTC), dt.date(2026, 12, 24), "26/12/25"),
    ],
)
def test_collect_skips_themes_when_index_bar_is_not_expected_day(
    context: JobContext,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    now: dt.datetime,
    index_day: dt.date,
    expected: str,
) -> None:
    _add_index(session, days=3, start=index_day - dt.timedelta(days=2))
    symbol_id = _add_symbol(session, "005930")
    _add_bars(session, symbol_id, [100.0, 110.0, 121.0], index_day - dt.timedelta(days=2))
    custom_id = _add_group(session, "조방원", SectorGroupKind.CUSTOM, Market.KR, (symbol_id,))
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("010140")])
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, now)

    # 실패가 아니다. 테마는 부르지 않고, 일봉으로 계산하는 그룹 값은 저장한다
    assert result.failed_targets == ()
    assert result.notes == (
        f"테마 수집 안 함: KR (지수 일봉 {index_day:%y/%m/%d}, 기대 {expected})",
    )
    assert (fake.list_calls, fake.calls) == (0, [])
    assert _count(session, models.SectorGroup) == 1
    assert (result.row_count, len(_daily(session, custom_id))) == (2, 2)


def test_collect_without_index_bars_does_nothing(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_symbol(session, "KOSPI", kind=SymbolKind.INDEX)  # 지수는 있고 일봉이 없다
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("010140")])
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert (result.row_count, result.failed_targets, result.adapters) == (0, (), ())
    assert (fake.list_calls, fake.calls) == (0, [])
    assert _count(session, models.SectorGroup) == 0


def test_collect_uses_last_index_bar_date(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session, days=3, start=dt.date(2026, 12, 23))  # 마지막 일봉은 12-25
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("010140")])
    _register(monkeypatch, config, fake)

    # 토요일 12:00. 금요일(12-25)의 값을 받는 때다
    sectors.collect(context, Market.KR, dt.datetime(2026, 12, 26, 3, 0, tzinfo=dt.UTC))

    assert list(_daily(session, _group(session, "030").id)) == [dt.date(2026, 12, 25)]


def test_collect_empty_list_fails(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    group_id = _add_group(session, "조선", SectorGroupKind.THEME, Market.KR, source_code="030")
    fake = FakeSectorSource([])
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert (result.row_count, result.failed_targets) == (0, ("KR:theme",))
    assert fake.calls == []
    assert _daily(session, group_id) == {}


def test_collect_list_error_fails(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.errors["list"] = _temporary("HTTP 429")
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert (result.failed_targets, result.error_kind) == (("KR:theme",), ErrorKind.TEMPORARY)
    assert fake.calls == []


def test_collect_name_conflict_fails_that_theme(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    # `조선`은 이번 목록에도 있는 그룹(900)이 쓰고 있다
    _add_group(session, "조선", SectorGroupKind.THEME, Market.KR, source_code="900")
    renamed_id = _add_group(session, "원전", SectorGroupKind.THEME, Market.KR, source_code="155")
    fake = FakeSectorSource(
        [
            SectorGroupRef(code="900", name="조선"),
            SectorGroupRef(code="030", name="조선"),  # 새 테마의 이름이 겹친다
            SectorGroupRef(code="155", name="조선"),  # 있던 테마의 새 이름이 겹친다
            SectorGroupRef(code="200", name="방위산업"),
        ]
    )
    for code in ("900", "030", "155", "200"):
        fake.put(code, [_member("010140")])
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert result.failed_targets == ("KR:theme:030", "KR:theme:155")
    # 새 테마는 저장하지 못해 부르지 않고, 있던 테마는 옛 이름으로 값을 계속 받는다
    assert result.row_count == 3
    assert [code for code, _, _ in fake.calls] == ["900", "900", "155", "155", "200", "200"]
    assert _count(session, models.SectorGroup) == 3
    assert (_group(session, "900").name, _group(session, "155").name) == ("조선", "원전")
    assert list(_daily(session, renamed_id)) == [LAST]


def test_collect_theme_with_new_code_and_same_name_continues_group(
    context: JobContext,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _add_index(session)
    symbol_id = _add_symbol(session, "010140")
    # `조선`의 코드가 900에서 030으로 바뀌었다(900은 목록에서 사라졌다)
    old_id = _add_group(
        session, "조선", SectorGroupKind.THEME, Market.KR, (symbol_id,), source_code="900"
    )
    session.add(models.SectorDaily(group_id=old_id, date=dt.date(2026, 12, 29), change_pct=1.0))
    session.commit()
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("329180")])
    _register(monkeypatch, config, fake)

    with caplog.at_level(logging.INFO, logger="alpha_desk.collectors.sectors"):
        result = sectors.collect(context, Market.KR, NOW)

    assert (result.row_count, result.failed_targets) == (1, ())
    assert "KR:030" in caplog.text and "900" in caplog.text
    # 같은 그룹에 이어 쌓는다. 지난 값이 남고 구성은 새로 받은 것으로 바뀐다
    assert _count(session, models.SectorGroup) == 1
    assert _group(session, "030").id == old_id
    assert sorted(_daily(session, old_id)) == [dt.date(2026, 12, 29), LAST]
    assert set(_members(session, old_id)) == {"329180"}
    # 다시 실행하면 코드로 찾는다
    assert sectors.collect(context, Market.KR, NOW).failed_targets == ()
    assert _count(session, models.SectorGroup) == 1


def test_collect_same_name_in_other_kind_is_not_conflict(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    _add_group(session, "조선", SectorGroupKind.CUSTOM, Market.KR)
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    fake.put("030", [_member("010140")])
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert (result.row_count, result.failed_targets) == (1, ())


def test_collect_without_adapter_skips_themes(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")], available=False)
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.KR, NOW)

    assert (result.row_count, result.failed_targets, result.adapters) == (0, (), ())
    assert fake.list_calls == 0


def test_collect_us_does_not_call_theme_source(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session, Market.US)
    settings.put(session, "route.sectors", {"KR": ["kiwoom"], "US": ["kiwoom"]})
    session.commit()
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    _register(monkeypatch, config, fake)

    result = sectors.collect(context, Market.US, NOW)

    assert (result.row_count, result.failed_targets) == (0, ())
    assert fake.list_calls == 0


def test_collect_rejects_bad_periods(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _add_index(session)
    settings.put(session, "leading.periods", [])
    session.commit()
    _register(monkeypatch, config, FakeSectorSource())

    with pytest.raises(ValueError, match=r"leading\.periods"):
        sectors.collect(context, Market.KR, NOW)


# ---- 그룹 값 계산 ----


def test_collect_etf_group_returns_at_period_boundaries(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _register(monkeypatch, config, FakeSectorSource())
    _add_index(session, Market.US, days=62, start=START)
    etf_id = _add_symbol(session, "XLK", Market.US, SymbolKind.ETF)
    _add_bars(session, etf_id, [100.0 + offset for offset in range(62)])
    members = tuple(_add_symbol(session, code, Market.US) for code in ("AAPL", "MSFT"))
    group_id = _add_group(
        session, "기술", SectorGroupKind.ETF, member_ids=members, etf_symbol_id=etf_id
    )

    result = sectors.collect(context, Market.US, NOW)

    # 첫날은 전 거래일 종가가 없어 저장하지 않는다
    assert (result.row_count, result.failed_targets, result.adapters) == (61, (), ())
    daily = _daily(session, group_id)
    assert sorted(daily) == [_day(offset) for offset in range(1, 62)]
    assert daily[_day(1)].change_pct == pytest.approx(1.0)
    # 미국은 일봉에 거래대금이 없어 비우고, 종목 수는 구성 종목 수다
    assert (daily[_day(1)].trade_value, daily[_day(1)].member_count) == (None, 2)
    returns = _returns(session, group_id)
    # 20거래일 전 종가가 있는 날부터, 60거래일 전 종가가 있는 날부터 수익률이 있다
    assert (_day(19), 20) not in returns
    assert returns[(_day(20), 20)] == pytest.approx(20.0)
    assert returns[(_day(61), 20)] == pytest.approx((161 / 141 - 1) * 100)
    assert (_day(59), 60) not in returns
    assert returns[(_day(60), 60)] == pytest.approx(60.0)
    assert returns[(_day(61), 60)] == pytest.approx((161 / 101 - 1) * 100)
    assert len(returns) == 42 + 2


def test_collect_etf_group_skips_dates_without_etf_bar(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _register(monkeypatch, config, FakeSectorSource())
    _add_index(session, Market.US, days=6, start=START)
    etf_id = _add_symbol(session, "XLK", Market.US, SymbolKind.ETF)
    _add_bars(session, etf_id, [100.0, 110.0], _day(2))  # 지수보다 늦게 시작하고 일찍 끝난다
    _add_bars(session, etf_id, [50.0], _day(9))  # 지수 일봉이 없는 날짜
    no_bars = _add_symbol(session, "IGV", Market.US, SymbolKind.ETF)
    group_id = _add_group(session, "기술", SectorGroupKind.ETF, etf_symbol_id=etf_id)
    empty_id = _add_group(session, "소프트웨어", SectorGroupKind.ETF, etf_symbol_id=no_bars)
    unset_id = _add_group(session, "방산", SectorGroupKind.ETF)

    result = sectors.collect(context, Market.US, NOW)

    assert (result.row_count, result.failed_targets) == (1, ())
    daily = _daily(session, group_id)
    assert list(daily) == [_day(3)]
    assert daily[_day(3)].change_pct == pytest.approx(10.0)
    assert daily[_day(3)].member_count == 0
    assert _returns(session, group_id) == {}  # 일봉이 모자라 기간 수익률이 없다
    assert _daily(session, empty_id) == {}
    assert _daily(session, unset_id) == {}


def test_collect_etf_group_sums_member_trade_values(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _register(monkeypatch, config, FakeSectorSource())
    _add_index(session, Market.KR, days=3, start=START)
    etf_id = _add_symbol(session, "091160", kind=SymbolKind.ETF)
    _add_bars(session, etf_id, [100.0, 102.0, 51.0], trade_value=9)
    first = _add_symbol(session, "005930")
    _add_bars(session, first, [10.0, 10.0, 10.0], trade_value=500)
    second = _add_symbol(session, "000660")
    _add_bars(session, second, [10.0], _day(2), trade_value=300)  # 마지막 날에만 일봉이 있다
    group_id = _add_group(
        session,
        "반도체",
        SectorGroupKind.ETF,
        Market.KR,
        (first, second),
        etf_symbol_id=etf_id,
    )

    sectors.collect(context, Market.KR, NOW)

    daily = _daily(session, group_id)
    # 등락률은 ETF의 것이고, 거래대금은 그날 일봉이 있는 구성 종목의 합이다
    assert (daily[_day(1)].change_pct, daily[_day(1)].trade_value) == (pytest.approx(2.0), 500)
    assert (daily[_day(2)].change_pct, daily[_day(2)].trade_value) == (pytest.approx(-50.0), 800)
    assert daily[_day(2)].member_count == 2


def test_collect_custom_group_averages_members(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _register(monkeypatch, config, FakeSectorSource())
    _add_index(session, Market.KR, days=4, start=START)
    settings.put(session, "leading.periods", [2, 3])
    session.commit()
    long_id = _add_symbol(session, "005930")
    _add_bars(session, long_id, [100.0, 110.0, 121.0, 133.1], trade_value=1_000)
    short_id = _add_symbol(session, "000660")
    _add_bars(session, short_id, [200.0, 190.0, 209.0], _day(1), trade_value=200)  # 하루 늦다
    none_id = _add_symbol(session, "035420")  # 일봉이 없는 종목
    group_id = _add_group(
        session, "조방원", SectorGroupKind.CUSTOM, Market.KR, (long_id, short_id, none_id)
    )

    result = sectors.collect(context, Market.KR, NOW)

    assert result.row_count == 3
    daily = _daily(session, group_id)
    assert sorted(daily) == [_day(1), _day(2), _day(3)]
    # 둘째 종목은 전 거래일 종가가 없는 날에 평균에서 빠진다
    assert daily[_day(1)].change_pct == pytest.approx(10.0)
    assert (daily[_day(1)].member_count, daily[_day(1)].trade_value) == (1, 1_000)
    assert daily[_day(2)].change_pct == pytest.approx((10.0 - 5.0) / 2)
    assert (daily[_day(2)].member_count, daily[_day(2)].trade_value) == (2, 1_200)
    assert daily[_day(3)].change_pct == pytest.approx((10.0 + 10.0) / 2)
    returns = _returns(session, group_id)
    assert set(returns) == {(_day(2), 2), (_day(3), 2), (_day(3), 3)}
    # 일봉이 모자란 종목은 그 기간의 평균에서 뺀다
    assert returns[(_day(2), 2)] == pytest.approx(21.0)
    assert returns[(_day(3), 2)] == pytest.approx((21.0 + 4.5) / 2)
    assert returns[(_day(3), 3)] == pytest.approx(33.1)


def test_collect_custom_group_without_usable_members_stores_nothing(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _register(monkeypatch, config, FakeSectorSource())
    _add_index(session, Market.KR, days=3, start=START)
    symbol_id = _add_symbol(session, "005930")
    _add_bars(session, symbol_id, [100.0], _day(2))  # 전 거래일 종가가 없다
    group_id = _add_group(session, "조방원", SectorGroupKind.CUSTOM, Market.KR, (symbol_id,))
    empty_id = _add_group(session, "빈 그룹", SectorGroupKind.CUSTOM, Market.KR)

    result = sectors.collect(context, Market.KR, NOW)

    assert result.row_count == 0
    assert _daily(session, group_id) == {}
    assert _daily(session, empty_id) == {}


def test_collect_group_values_resume_from_last_stored_date(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _register(monkeypatch, config, FakeSectorSource())
    settings.put(session, "leading.periods", [2])
    session.commit()
    index_id = _add_index(session, Market.US, days=4, start=START)
    etf_id = _add_symbol(session, "XLK", Market.US, SymbolKind.ETF)
    _add_bars(session, etf_id, [100.0, 110.0, 121.0, 133.1])
    group_id = _add_group(session, "기술", SectorGroupKind.ETF, etf_symbol_id=etf_id)
    assert sectors.collect(context, Market.US, NOW).row_count == 3

    # 지난 날짜의 값을 흔들어 두고 일봉을 이틀 더한다. 마지막 저장 날짜부터만 다시 계산한다
    stored = _daily(session, group_id)
    stored[_day(2)].change_pct = 99.0
    stored[_day(3)].change_pct = 99.0
    session.commit()
    _add_bars(session, index_id, [100.0, 100.0], _day(4))
    _add_bars(session, etf_id, [133.1, 266.2], _day(4))

    result = sectors.collect(context, Market.US, NOW)

    assert result.row_count == 3  # 마지막 저장 날짜와 새 이틀
    daily = _daily(session, group_id)
    assert sorted(daily) == [_day(offset) for offset in range(1, 6)]
    assert daily[_day(2)].change_pct == 99.0  # 앞 날짜는 건드리지 않는다
    assert daily[_day(3)].change_pct == pytest.approx(10.0)  # 마지막 저장 날짜는 덮어쓴다
    assert daily[_day(5)].change_pct == pytest.approx(100.0)
    returns = _returns(session, group_id)
    assert sorted(returns) == [(_day(offset), 2) for offset in range(2, 6)]
    assert returns[(_day(5), 2)] == pytest.approx(100.0)


def test_collect_group_values_twice_keeps_row_counts(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _register(monkeypatch, config, FakeSectorSource())
    _add_index(session, Market.US, days=30, start=START)
    etf_id = _add_symbol(session, "XLK", Market.US, SymbolKind.ETF)
    _add_bars(session, etf_id, [100.0 + offset for offset in range(30)])
    _add_group(session, "기술", SectorGroupKind.ETF, etf_symbol_id=etf_id)
    assert sectors.collect(context, Market.US, NOW).row_count == 29
    before = (_count(session, models.SectorDaily), _count(session, models.SectorReturn))

    result = sectors.collect(context, Market.US, NOW)

    assert result.row_count == 1  # 마지막 날짜만 다시 계산한다
    assert before == (29, 10)
    assert (_count(session, models.SectorDaily), _count(session, models.SectorReturn)) == before


def test_collect_skips_inactive_and_other_market_groups(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _register(monkeypatch, config, FakeSectorSource())
    _add_index(session, Market.US, days=3, start=START)
    etf_id = _add_symbol(session, "XLK", Market.US, SymbolKind.ETF)
    _add_bars(session, etf_id, [100.0, 110.0, 121.0])
    off_id = _add_group(session, "꺼짐", SectorGroupKind.ETF, etf_symbol_id=etf_id, is_active=False)
    kr_id = _add_group(session, "국장", SectorGroupKind.ETF, Market.KR, etf_symbol_id=etf_id)
    theme_id = _add_group(session, "테마", SectorGroupKind.THEME, etf_symbol_id=etf_id)
    on_id = _add_group(session, "기술", SectorGroupKind.ETF, etf_symbol_id=etf_id)

    result = sectors.collect(context, Market.US, NOW)

    assert result.row_count == 2
    assert len(_daily(session, on_id)) == 2
    assert [_daily(session, group_id) for group_id in (off_id, kr_id, theme_id)] == [{}, {}, {}]


def test_collect_kr_computes_groups_during_market_hours(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    fake = FakeSectorSource([SectorGroupRef(code="030", name="조선")])
    _register(monkeypatch, config, fake)
    _add_index(session, Market.KR, days=3, start=START)
    symbol_id = _add_symbol(session, "005930")
    _add_bars(session, symbol_id, [100.0, 110.0, 121.0])
    group_id = _add_group(session, "조방원", SectorGroupKind.CUSTOM, Market.KR, (symbol_id,))

    result = sectors.collect(context, Market.KR, dt.datetime(2026, 12, 30, 3, 0, tzinfo=dt.UTC))

    # 테마만 건너뛰고 그룹 값은 계산한다
    assert (result.row_count, fake.list_calls) == (2, 0)
    assert len(_daily(session, group_id)) == 2
