import dataclasses
import datetime as dt
import logging

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from alpha_desk import routing
from alpha_desk.collectors import (
    FormatChange,
    JobContext,
    JobResult,
    merge_results,
    prices,
    trailing_return,
    years_before,
)
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    DailyBar,
    ErrorKind,
    FormatChangedError,
    InvestorFlow,
    Market,
    NotSupportedError,
    RunStatus,
    SectorGroupKind,
    SymbolKind,
    TemporaryError,
)
from alpha_desk.models import (
    CollectRun,
    PriceDaily,
    SectorGroup,
    SectorMember,
    Symbol,
    SymbolCode,
)
from alpha_desk.scheduler import KST, Scheduler

TODAY = dt.date(2026, 12, 24)
BACKFILL_START = dt.date(2021, 12, 24)  # 초기값인 5년 전


class FakeSource:
    """제공자 코드별로 정해 둔 일봉이나 오류를 돌려주고, 받은 호출을 적어 두는 가짜 어댑터."""

    def __init__(self, name: str, bars: dict[str, list[DailyBar]], available: bool = True) -> None:
        self.name = name
        self.bars = bars
        self.errors: dict[str, Exception] = {}
        self.call_errors: dict[int, Exception] = {}  # n번째 호출(1부터)만 실패하게 한다
        self.calls: list[tuple[str, dt.date, dt.date]] = []
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        return None

    def daily_bars(
        self, market: Market, kind: SymbolKind, code: str, start: dt.date, end: dt.date
    ) -> list[DailyBar]:
        self.calls.append((code, start, end))
        if len(self.calls) in self.call_errors:
            raise self.call_errors[len(self.calls)]
        if code in self.errors:
            raise self.errors[code]
        return [bar for bar in self.bars.get(code, []) if start <= bar.date <= end]

    def investor_flows(self, code: str, start: dt.date, end: dt.date) -> list[InvestorFlow]:
        return []  # 국내 수집 작업이 일봉 다음에 수급을 부른다. 수급은 test_flows에서 본다


def _bars(count: int, end: dt.date = TODAY, close: float = 100.0) -> list[DailyBar]:
    """`end`까지의 평일 `count`개. 종가는 날마다 1씩 오른다."""
    days: list[dt.date] = []
    day = end
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= dt.timedelta(days=1)
    return [
        DailyBar(date=day, open=close, high=close + i, low=close, close=close + i, volume=1000 + i)
        for i, day in enumerate(reversed(days))
    ]


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config=config, session_factory=create_session_factory(engine))


def _register(monkeypatch: pytest.MonkeyPatch, config: Config, *fakes: FakeSource) -> None:
    factories = [lambda _config, fake=fake: fake for fake in fakes]
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", factories)
    routing.register_adapters(config)


def _add_symbol(
    session: Session,
    market: Market,
    code: str,
    kind: SymbolKind = SymbolKind.STOCK,
    **values: object,
) -> int:
    values = {"is_watch": True, **values}
    currency = "KRW" if market == Market.KR else "USD"
    symbol = Symbol(market=market, code=code, name=code, kind=kind, currency=currency, **values)
    session.add(symbol)
    session.commit()
    return symbol.id


def _stored(session: Session, symbol_id: int) -> list[PriceDaily]:
    session.expire_all()
    return list(
        session.scalars(
            select(PriceDaily).where(PriceDaily.symbol_id == symbol_id).order_by(PriceDaily.date)
        )
    )


def _symbol(session: Session, symbol_id: int) -> Symbol:
    session.expire_all()
    return session.get_one(Symbol, symbol_id)


def test_collect_first_load_backfills_and_records_source(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {"005930": _bars(10)})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, Market.KR, "005930")

    result = prices.collect(context, Market.KR, TODAY)

    assert result == JobResult(row_count=10, adapters=("kiwoom",))
    assert kiwoom.calls == [("005930", BACKFILL_START, TODAY)]
    rows = _stored(session, symbol_id)
    assert [row.date for row in rows] == [bar.date for bar in kiwoom.bars["005930"]]
    last = rows[-1]
    assert (last.open, last.high, last.low, last.close, last.volume, last.trade_value) == (
        100.0,
        109.0,
        100.0,
        109.0,
        1009,
        None,
    )
    assert _symbol(session, symbol_id).price_source == "kiwoom"


def test_collect_incremental_starts_at_sixth_last_date(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    bars = _bars(12)
    kiwoom = FakeSource("kiwoom", {"005930": bars[:10]})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, Market.KR, "005930")
    prices.collect(context, Market.KR, bars[9].date)
    kiwoom.bars["005930"] = bars
    kiwoom.calls.clear()

    result = prices.collect(context, Market.KR, TODAY)

    assert kiwoom.calls == [("005930", bars[4].date, TODAY)]  # 저장된 10개의 뒤에서 여섯 번째
    assert result.row_count == 7  # 덮어쓴 5개와 새 날짜 2개
    assert [row.date for row in _stored(session, symbol_id)] == [bar.date for bar in bars]


def test_collect_overwrites_last_five_dates(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    bars = _bars(10)
    kiwoom = FakeSource("kiwoom", {"005930": bars})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, Market.KR, "005930")
    prices.collect(context, Market.KR, TODAY)
    # 최근 봉의 값이 나중에 바뀌어 온다. 기준 날짜(뒤에서 여섯 번째)의 종가는 그대로다
    changed = [dataclasses.replace(bar, close=bar.close * 1.005, volume=7) for bar in bars[5:]]
    kiwoom.bars["005930"] = bars[:5] + changed
    kiwoom.calls.clear()

    result = prices.collect(context, Market.KR, TODAY)

    assert result == JobResult(row_count=5, adapters=("kiwoom",))
    assert len(kiwoom.calls) == 1  # 전체 재적재는 없다
    rows = _stored(session, symbol_id)
    assert [row.close for row in rows[:5]] == [bar.close for bar in bars[:5]]
    assert [(row.close, row.volume) for row in rows[5:]] == [(b.close, 7) for b in changed]


def test_collect_adjusted_price_change_reloads_everything(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    bars = _bars(10)
    kiwoom = FakeSource("kiwoom", {"005930": bars})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, Market.KR, "005930")
    prices.collect(context, Market.KR, TODAY)
    # 액면분할로 과거 종가가 모두 반으로 바뀌고, 가장 오래된 날짜는 더 오지 않는다
    split = [dataclasses.replace(bar, close=bar.close / 2) for bar in bars[1:]]
    kiwoom.bars["005930"] = split
    kiwoom.calls.clear()

    result = prices.collect(context, Market.KR, TODAY)

    assert kiwoom.calls == [("005930", bars[4].date, TODAY), ("005930", BACKFILL_START, TODAY)]
    assert result.row_count == 9
    rows = _stored(session, symbol_id)
    assert [(row.date, row.close) for row in rows] == [(bar.date, bar.close) for bar in split]


def test_collect_small_close_difference_is_not_a_reload(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    bars = _bars(10)
    kiwoom = FakeSource("kiwoom", {"005930": bars})
    _register(monkeypatch, config, kiwoom)
    _add_symbol(session, Market.KR, "005930")
    prices.collect(context, Market.KR, TODAY)
    kiwoom.bars["005930"] = [dataclasses.replace(bar, close=bar.close * 1.00009) for bar in bars]
    kiwoom.calls.clear()

    prices.collect(context, Market.KR, TODAY)

    assert len(kiwoom.calls) == 1  # 0.01% 이하의 차이는 수정주가 변경으로 보지 않는다


def test_collect_recorded_source_is_the_only_one_used(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {"ND:AAPL": _bars(10)})
    yahoo = FakeSource("yahoo", {"AAPL": _bars(10, close=200.0)})
    _register(monkeypatch, config, kiwoom, yahoo)
    symbol_id = _add_symbol(session, Market.US, "AAPL", price_source="yahoo")

    result = prices.collect(context, Market.US, TODAY)

    assert result == JobResult(row_count=10, adapters=("yahoo",))
    assert kiwoom.calls == []
    assert _stored(session, symbol_id)[0].close == 200.0


def test_collect_recorded_source_failure_does_not_switch(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {})
    kiwoom.errors["ND:AAPL"] = TemporaryError("kiwoom", "daily_bars", "시간 초과")
    yahoo = FakeSource("yahoo", {"AAPL": _bars(10)})
    _register(monkeypatch, config, kiwoom, yahoo)
    symbol_id = _add_symbol(session, Market.US, "AAPL", price_source="kiwoom")
    session.add(SymbolCode(symbol_id=symbol_id, adapter="kiwoom", code="ND:AAPL"))
    session.commit()

    result = prices.collect(context, Market.US, TODAY)

    assert result == JobResult(
        failed_targets=("US:AAPL",), adapters=("kiwoom",), error_kind=ErrorKind.TEMPORARY
    )
    assert yahoo.calls == []
    assert _stored(session, symbol_id) == []


def test_collect_finds_kiwoom_us_exchange_and_saves_it(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {"NY:SPY": _bars(10)})
    yahoo = FakeSource("yahoo", {"SPY": _bars(10)})
    _register(monkeypatch, config, kiwoom, yahoo)
    symbol_id = _add_symbol(session, Market.US, "SPY", SymbolKind.ETF)

    result = prices.collect(context, Market.US, TODAY)

    assert result == JobResult(row_count=10, adapters=("kiwoom",))
    assert [call[0] for call in kiwoom.calls] == ["ND:SPY", "NY:SPY"]
    assert yahoo.calls == []
    assert session.get_one(SymbolCode, (symbol_id, "kiwoom")).code == "NY:SPY"
    assert _symbol(session, symbol_id).price_source == "kiwoom"

    kiwoom.calls.clear()
    prices.collect(context, Market.US, TODAY)
    assert [call[0] for call in kiwoom.calls] == ["NY:SPY"]  # 저장한 코드를 바로 쓴다


def test_collect_moves_to_next_adapter_when_no_exchange_has_data(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {})
    yahoo = FakeSource("yahoo", {"BRK.B": _bars(10)})
    _register(monkeypatch, config, kiwoom, yahoo)
    symbol_id = _add_symbol(session, Market.US, "BRK.B")

    result = prices.collect(context, Market.US, TODAY)

    assert result == JobResult(row_count=10, adapters=("kiwoom", "yahoo"))
    assert [call[0] for call in kiwoom.calls] == ["ND:BRK.B", "NY:BRK.B", "NA:BRK.B"]
    assert [call[0] for call in yahoo.calls] == ["BRK.B"]
    assert session.get(SymbolCode, (symbol_id, "kiwoom")) is None
    assert _symbol(session, symbol_id).price_source == "yahoo"


@pytest.mark.parametrize(
    "error",
    [
        TemporaryError("kiwoom", "daily_bars", "시간 초과"),
        AuthError("kiwoom", "daily_bars", "등록되지 않은 IP"),
    ],
)
def test_collect_first_load_does_not_switch_on_auth_or_temporary_error(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    error: AdapterError,
) -> None:
    kiwoom = FakeSource("kiwoom", {})
    kiwoom.errors["ND:AAPL"] = error
    yahoo = FakeSource("yahoo", {"AAPL": _bars(10)})
    _register(monkeypatch, config, kiwoom, yahoo)
    symbol_id = _add_symbol(session, Market.US, "AAPL")

    result = prices.collect(context, Market.US, TODAY)

    # 일시 장애로 출처가 yahoo에 굳지 않게 그 종목은 실패로 두고 다음 실행에서 다시 시도한다
    assert result == JobResult(
        failed_targets=("US:AAPL",), adapters=("kiwoom",), error_kind=error.kind
    )
    assert yahoo.calls == []
    assert _stored(session, symbol_id) == []
    assert _symbol(session, symbol_id).price_source is None


def test_collect_first_load_switches_on_not_supported_and_logs_it(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    kiwoom = FakeSource("kiwoom", {})
    kiwoom.errors["ND:AAPL"] = NotSupportedError("kiwoom", "daily_bars", "지원하지 않는 종류")
    yahoo = FakeSource("yahoo", {"AAPL": _bars(10)})
    _register(monkeypatch, config, kiwoom, yahoo)
    symbol_id = _add_symbol(session, Market.US, "AAPL")

    with caplog.at_level(logging.WARNING, logger="alpha_desk.collectors.prices"):
        result = prices.collect(context, Market.US, TODAY)

    assert result == JobResult(row_count=10, adapters=("kiwoom", "yahoo"))  # 흔적은 로그에만 남는다
    assert _symbol(session, symbol_id).price_source == "yahoo"
    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    message = record.getMessage()
    assert "US:AAPL" in message and "kiwoom" in message and "지원하지 않는 종류" in message


def test_collect_first_load_switch_on_format_changed_keeps_the_trace(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    kiwoom = FakeSource("kiwoom", {})
    kiwoom.errors["ND:AAPL"] = FormatChangedError(
        "kiwoom", "daily_bars", "종가 없음", raw_response="원본"
    )
    yahoo = FakeSource("yahoo", {"AAPL": _bars(10)})
    _register(monkeypatch, config, kiwoom, yahoo)
    symbol_id = _add_symbol(session, Market.US, "AAPL")

    with caplog.at_level(logging.WARNING, logger="alpha_desk.collectors.prices"):
        result = prices.collect(context, Market.US, TODAY)

    # 뒤 어댑터가 성공해 실패 대상은 없지만 형식 변경의 종류와 원본 응답은 남는다
    assert result == JobResult(
        row_count=10,
        adapters=("kiwoom", "yahoo"),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response="원본",
        format_changes=(FormatChange("kiwoom", "종가 없음"),),
    )
    assert _symbol(session, symbol_id).price_source == "yahoo"
    assert "kiwoom" in caplog.text and "종가 없음" in caplog.text
    assert "원본" not in caplog.text  # 응답 원문은 로그에 남기지 않는다


def test_collect_format_changed_then_temporary_error_fails_as_format_changed(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {})
    kiwoom.errors["ND:AAPL"] = FormatChangedError(
        "kiwoom", "daily_bars", "종가 없음", raw_response="원본"
    )
    yahoo = FakeSource("yahoo", {})
    yahoo.errors["AAPL"] = TemporaryError("yahoo", "daily_bars", "시간 초과")
    _register(monkeypatch, config, kiwoom, yahoo)
    symbol_id = _add_symbol(session, Market.US, "AAPL")

    result = prices.collect(context, Market.US, TODAY)

    assert result == JobResult(
        failed_targets=("US:AAPL",),
        adapters=("kiwoom", "yahoo"),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response="원본",
        format_changes=(FormatChange("kiwoom", "종가 없음"),),
    )
    assert _symbol(session, symbol_id).price_source is None


def test_collect_no_data_switch_is_logged(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    kiwoom = FakeSource("kiwoom", {})
    yahoo = FakeSource("yahoo", {"BRK.B": _bars(10)})
    _register(monkeypatch, config, kiwoom, yahoo)
    _add_symbol(session, Market.US, "BRK.B")

    with caplog.at_level(logging.WARNING, logger="alpha_desk.collectors.prices"):
        prices.collect(context, Market.US, TODAY)

    (record,) = caplog.records
    message = record.getMessage()
    assert "US:BRK.B" in message and "kiwoom" in message and "자료 없음" in message


def test_collect_exchange_search_error_does_not_save_symbol_code(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {"NA:SPY": _bars(10)})
    kiwoom.errors["NY:SPY"] = TemporaryError("kiwoom", "daily_bars", "시간 초과")
    yahoo = FakeSource("yahoo", {"SPY": _bars(10)})
    _register(monkeypatch, config, kiwoom, yahoo)
    symbol_id = _add_symbol(session, Market.US, "SPY", SymbolKind.ETF)

    result = prices.collect(context, Market.US, TODAY)

    assert result.failed_targets == ("US:SPY",)
    assert [call[0] for call in kiwoom.calls] == ["ND:SPY", "NY:SPY"]  # 오류 뒤로는 찾지 않는다
    assert session.get(SymbolCode, (symbol_id, "kiwoom")) is None
    assert _stored(session, symbol_id) == []


def test_collect_one_symbol_failure_keeps_the_rest_going(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {"005930": _bars(10), "035420": _bars(8)})
    kiwoom.errors["000660"] = FormatChangedError(
        "kiwoom", "daily_bars", "종가 없음", raw_response='{"stk_dt_pole_chart_qry": [{}]}'
    )
    _register(monkeypatch, config, kiwoom)
    first = _add_symbol(session, Market.KR, "005930")
    broken = _add_symbol(session, Market.KR, "000660")
    last = _add_symbol(session, Market.KR, "035420")

    result = prices.collect(context, Market.KR, TODAY)

    assert result == JobResult(
        row_count=18,
        failed_targets=("KR:000660",),
        adapters=("kiwoom",),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response='{"stk_dt_pole_chart_qry": [{}]}',
        format_changes=(FormatChange("kiwoom", "종가 없음"),),
    )
    assert (len(_stored(session, first)), len(_stored(session, last))) == (10, 8)
    assert _stored(session, broken) == []
    assert _symbol(session, broken).price_source is None


def test_collect_incremental_without_new_bars_is_not_a_failure(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    bars = _bars(10)
    kiwoom = FakeSource("kiwoom", {"005930": bars})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, Market.KR, "005930")
    prices.collect(context, Market.KR, TODAY)

    # 휴일이라 새 봉이 없다. 겹쳐 받은 다섯 날짜만 덮어쓴다
    result = prices.collect(context, Market.KR, TODAY + dt.timedelta(days=1))

    assert result == JobResult(row_count=5, adapters=("kiwoom",))
    assert len(_stored(session, symbol_id)) == 10


def test_collect_incremental_empty_response_keeps_stored_bars(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    bars = _bars(10)
    kiwoom = FakeSource("kiwoom", {"005930": bars})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, Market.KR, "005930")
    prices.collect(context, Market.KR, TODAY)
    kiwoom.bars["005930"] = []  # 아무것도 오지 않는다
    kiwoom.calls.clear()

    result = prices.collect(context, Market.KR, TODAY)

    assert result == JobResult(adapters=("kiwoom",))  # 처음 적재가 아니면 실패가 아니다
    assert len(kiwoom.calls) == 1  # 전체를 다시 요청하지 않는다
    assert len(_stored(session, symbol_id)) == 10


def test_collect_empty_response_with_few_stored_bars_is_not_a_failure(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    bars = _bars(3)  # 갓 상장해 기준 날짜가 없는 종목은 매번 처음처럼 받는다
    kiwoom = FakeSource("kiwoom", {"005930": bars})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, Market.KR, "005930")
    prices.collect(context, Market.KR, TODAY)
    kiwoom.bars["005930"] = []

    result = prices.collect(context, Market.KR, TODAY)

    assert result == JobResult(adapters=("kiwoom",))
    assert len(_stored(session, symbol_id)) == 3


def test_collect_targets_indexes_and_active_watch_symbols_of_the_market(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {"001": _bars(10), "005930": _bars(10)})
    _register(monkeypatch, config, kiwoom)
    index_id = _add_symbol(session, Market.KR, "KOSPI", SymbolKind.INDEX, is_watch=False)
    session.add(SymbolCode(symbol_id=index_id, adapter="kiwoom", code="001"))
    _add_symbol(session, Market.KR, "005930")
    _add_symbol(session, Market.KR, "000660", is_active=False)  # 꺼진 관심종목
    _add_symbol(session, Market.KR, "035420", is_watch=False)  # 관심종목이 아니다
    _add_symbol(session, Market.US, "AAPL")  # 다른 시장

    result = prices.collect(context, Market.KR, TODAY)

    assert result == JobResult(row_count=20, adapters=("kiwoom",))
    assert [call[0] for call in kiwoom.calls] == ["001", "005930"]  # 지수는 제공자 코드로 부른다
    assert _symbol(session, index_id).price_source == "kiwoom"


def _add_group(
    session: Session,
    market: Market,
    kind: SectorGroupKind,
    name: str,
    member_ids: list[int],
    etf_symbol_id: int | None = None,
    is_active: bool = True,
) -> None:
    group = SectorGroup(
        market=market, kind=kind, name=name, etf_symbol_id=etf_symbol_id, is_active=is_active
    )
    session.add(group)
    session.flush()
    session.add_all(SectorMember(group_id=group.id, symbol_id=member) for member in member_ids)
    session.commit()


def test_collect_targets_etf_and_members_of_active_etf_and_custom_groups(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    codes = ["SOXX", "NVDA", "AVGO", "LMT", "XLE", "XOM", "OFF", "TSLA", "IDLE"]
    yahoo = FakeSource("yahoo", {code: _bars(10) for code in codes})
    _register(monkeypatch, config, yahoo)
    ids = {code: _add_symbol(session, Market.US, code, is_watch=False) for code in codes[:6]}
    ids["OFF"] = _add_symbol(session, Market.US, "OFF", is_watch=False, is_active=False)
    ids["TSLA"] = _add_symbol(session, Market.US, "TSLA")  # 관심종목이면서 구성 종목이다
    _add_symbol(session, Market.US, "IDLE", is_watch=False)  # 어느 그룹에도 없다
    members = [ids["NVDA"], ids["AVGO"], ids["OFF"], ids["TSLA"]]
    _add_group(session, Market.US, SectorGroupKind.ETF, "반도체", members, ids["SOXX"])
    # 두 그룹에 걸친 종목(NVDA)도 한 번만 받는다
    _add_group(session, Market.US, SectorGroupKind.CUSTOM, "내 묶음", [ids["LMT"], ids["NVDA"]])
    _add_group(
        session, Market.US, SectorGroupKind.ETF, "에너지", [ids["XOM"]], ids["XLE"], is_active=False
    )

    result = prices.collect(context, Market.US, TODAY)

    assert [call[0] for call in yahoo.calls] == ["SOXX", "NVDA", "AVGO", "LMT", "TSLA"]
    assert result == JobResult(row_count=50, adapters=("yahoo",))
    assert _symbol(session, ids["SOXX"]).price_source == "yahoo"
    assert _symbol(session, ids["NVDA"]).is_watch is False  # 관심종목으로 바뀌지 않는다
    assert _stored(session, ids["XLE"]) == [] and _stored(session, ids["OFF"]) == []


def test_collect_skips_members_of_theme_groups_and_other_markets(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {"005930": _bars(10), "0015G0": _bars(10), "000660": _bars(10)})
    _register(monkeypatch, config, kiwoom)
    themed = _add_symbol(session, Market.KR, "0015G0", is_watch=False)  # 자동 등록된 종목
    both = _add_symbol(session, Market.KR, "005930", is_watch=False)  # 테마와 사용자 정의 그룹
    us_member = _add_symbol(session, Market.US, "NVDA", is_watch=False)
    _add_group(session, Market.KR, SectorGroupKind.THEME, "조선", [themed, both])
    _add_group(session, Market.KR, SectorGroupKind.INDUSTRY, "전기전자", [themed])
    _add_group(session, Market.KR, SectorGroupKind.CUSTOM, "내 묶음", [both])
    _add_group(session, Market.US, SectorGroupKind.CUSTOM, "미장 묶음", [us_member])

    result = prices.collect(context, Market.KR, TODAY)

    assert [call[0] for call in kiwoom.calls] == ["005930"]
    assert result == JobResult(row_count=10, adapters=("kiwoom",))
    assert _stored(session, themed) == []


def test_collect_without_available_adapter_skips_the_symbol(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {"005930": _bars(10)}, available=False)
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, Market.KR, "005930")

    result = prices.collect(context, Market.KR, TODAY)

    assert result == JobResult()  # 미설정은 실패가 아니다
    assert kiwoom.calls == []
    assert _stored(session, symbol_id) == []


def test_collect_recorded_source_not_available_skips_the_symbol(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {}, available=False)
    yahoo = FakeSource("yahoo", {"AAPL": _bars(10)})
    _register(monkeypatch, config, kiwoom, yahoo)
    _add_symbol(session, Market.US, "AAPL", price_source="kiwoom")

    result = prices.collect(context, Market.US, TODAY)

    assert result == JobResult()
    assert yahoo.calls == []  # 출처가 기록된 종목은 다른 어댑터로 넘어가지 않는다


def test_collect_kr_job_without_kiwoom_key_is_a_success(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    _register(monkeypatch, config, FakeSource("kiwoom", {}, available=False))
    _add_symbol(session, Market.KR, "KOSPI", SymbolKind.INDEX, is_watch=False)
    _add_symbol(session, Market.KR, "005930")

    Scheduler(context).run_job("collect_kr")

    run = session.scalars(select(CollectRun)).one()
    assert (run.status, run.row_count, run.adapter, run.error_kind) == (
        RunStatus.SUCCESS,
        0,
        None,
        None,
    )


def test_collect_us_without_kiwoom_key_still_loads_indexes_from_yahoo(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {}, available=False)
    yahoo = FakeSource("yahoo", {"^GSPC": _bars(10)})
    _register(monkeypatch, config, kiwoom, yahoo)
    index_id = _add_symbol(session, Market.US, "SPX", SymbolKind.INDEX, is_watch=False)
    session.add(SymbolCode(symbol_id=index_id, adapter="yahoo", code="^GSPC"))
    session.commit()

    result = prices.collect(context, Market.US, TODAY)

    assert result == JobResult(row_count=10, adapters=("yahoo",))
    assert _symbol(session, index_id).price_source == "yahoo"


def test_collect_without_any_data_fails_the_symbol(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    _register(monkeypatch, config, FakeSource("kiwoom", {}))
    symbol_id = _add_symbol(session, Market.KR, "999999")

    result = prices.collect(context, Market.KR, TODAY)

    assert result == JobResult(
        failed_targets=("KR:999999",), adapters=("kiwoom",), error_kind=ErrorKind.NOT_SUPPORTED
    )
    assert _symbol(session, symbol_id).price_source is None


def test_collect_unexpected_exception_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {})
    kiwoom.errors["005930"] = RuntimeError("터짐")
    _register(monkeypatch, config, kiwoom)
    _add_symbol(session, Market.KR, "005930")

    with pytest.raises(RuntimeError):
        prices.collect(context, Market.KR, TODAY)


def test_merge_results_sums_and_prefers_format_changed() -> None:
    temporary = JobResult(
        row_count=1,
        failed_targets=("US:AAPL",),
        adapters=("kiwoom", "yahoo"),
        error_kind=ErrorKind.TEMPORARY,
    )
    changed = JobResult(
        row_count=2,
        failed_targets=("KR:005930",),
        adapters=("kiwoom",),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response="원본",
    )
    assert merge_results(temporary, JobResult(row_count=3), changed) == JobResult(
        row_count=6,
        failed_targets=("US:AAPL", "KR:005930"),
        adapters=("kiwoom", "yahoo"),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response="원본",
    )
    assert merge_results() == JobResult()


def test_merge_results_joins_format_changes_and_notes_once() -> None:
    kiwoom, dart = FormatChange("kiwoom", "종가 없음"), FormatChange("dart", "list 없음")
    first = JobResult(format_changes=(kiwoom,), notes=("알림 실패: telegram(급등락)",))
    # 원인이 다르면 같은 어댑터라도 다른 건이다
    second = JobResult(format_changes=(dart, kiwoom, FormatChange("kiwoom", "날짜 없음")))
    third = JobResult(notes=("알림 실패: telegram(급등락)", "알림 실패: discord(공시)"))

    merged = merge_results(first, second, third)

    assert merged.format_changes == (kiwoom, dart, FormatChange("kiwoom", "날짜 없음"))
    assert merged.notes == ("알림 실패: telegram(급등락)", "알림 실패: discord(공시)")
    # 원본 응답은 하나만 남아도 형식 변경은 모두 남는다
    changed = [
        JobResult(error_kind=ErrorKind.FORMAT_CHANGED, raw_response=name, format_changes=(change,))
        for name, change in (("키움 원본", kiwoom), ("다트 원본", dart))
    ]
    merged = merge_results(*changed)
    assert (merged.raw_response, merged.format_changes) == ("키움 원본", (kiwoom, dart))


def test_collect_other_errors_carry_no_format_changes(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeSource("kiwoom", {})
    kiwoom.errors["005930"] = TemporaryError("kiwoom", "daily_bars", "시간 초과")
    _register(monkeypatch, config, kiwoom)
    _add_symbol(session, Market.KR, "005930")

    result = prices.collect(context, Market.KR, TODAY)

    assert (result.error_kind, result.format_changes) == (ErrorKind.TEMPORARY, ())


def test_collect_kr_job_records_run_with_adapter(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    today = dt.datetime.now(KST).date()
    kiwoom = FakeSource("kiwoom", {"005930": _bars(10, end=today)})
    _register(monkeypatch, config, kiwoom)
    _add_symbol(session, Market.KR, "005930")

    Scheduler(context).run_job("collect_kr")

    run = session.scalars(select(CollectRun)).one()
    assert (run.job, run.status, run.row_count, run.adapter) == (
        "collect_kr",
        RunStatus.SUCCESS,
        10,
        "kiwoom",
    )
    assert kiwoom.calls[0][2] == today


def test_collect_us_job_records_failed_targets(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    yahoo = FakeSource("yahoo", {})
    yahoo.errors["AAPL"] = FormatChangedError("yahoo", "daily_bars", "열 없음", raw_response="원본")
    _register(monkeypatch, config, yahoo)
    _add_symbol(session, Market.US, "AAPL")

    Scheduler(context).run_job("collect_us")

    run = session.scalars(select(CollectRun)).one()
    assert (run.status, run.adapter, run.error_kind, run.raw_response) == (
        RunStatus.FAILED,
        "yahoo",
        ErrorKind.FORMAT_CHANGED,
        "원본",
    )
    assert "US:AAPL" in run.error_message


def test_collect_five_stored_bars_reload_from_backfill_start(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    bars = _bars(5)  # 기준이 될 여섯 번째 날짜가 없다
    kiwoom = FakeSource("kiwoom", {"005930": bars})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, Market.KR, "005930")
    prices.collect(context, Market.KR, TODAY)
    kiwoom.calls.clear()

    result = prices.collect(context, Market.KR, TODAY)

    assert kiwoom.calls == [("005930", BACKFILL_START, TODAY)]
    assert result.row_count == 5
    assert len(_stored(session, symbol_id)) == 5


def test_collect_six_stored_bars_start_at_the_first_date(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    bars = _bars(6)
    kiwoom = FakeSource("kiwoom", {"005930": bars})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, Market.KR, "005930")
    prices.collect(context, Market.KR, TODAY)
    kiwoom.calls.clear()

    result = prices.collect(context, Market.KR, TODAY)

    assert kiwoom.calls == [("005930", bars[0].date, TODAY)]  # 뒤에서 여섯 번째가 기준이다
    assert result.row_count == 5  # 기준 날짜는 덮어쓰지 않는다
    assert len(_stored(session, symbol_id)) == 6


def test_collect_reload_error_keeps_stored_bars(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    bars = _bars(10)
    kiwoom = FakeSource("kiwoom", {"005930": bars})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, Market.KR, "005930")
    prices.collect(context, Market.KR, TODAY)
    kiwoom.bars["005930"] = [dataclasses.replace(bar, close=bar.close / 2) for bar in bars]
    kiwoom.calls.clear()
    # 기준 날짜 확인은 되고, 전체를 다시 받는 두 번째 호출만 실패한다
    kiwoom.call_errors[2] = TemporaryError("kiwoom", "daily_bars", "시간 초과")

    result = prices.collect(context, Market.KR, TODAY)

    assert result == JobResult(
        failed_targets=("KR:005930",), adapters=("kiwoom",), error_kind=ErrorKind.TEMPORARY
    )
    assert len(kiwoom.calls) == 2
    rows = _stored(session, symbol_id)
    assert [(row.date, row.close) for row in rows] == [(bar.date, bar.close) for bar in bars]


def test_collect_missing_base_date_reloads_everything(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    bars = _bars(10)
    kiwoom = FakeSource("kiwoom", {"005930": bars})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, Market.KR, "005930")
    prices.collect(context, Market.KR, TODAY)
    kiwoom.bars["005930"] = bars[:4] + bars[5:]  # 기준 날짜(뒤에서 여섯 번째)가 오지 않는다
    kiwoom.calls.clear()

    result = prices.collect(context, Market.KR, TODAY)

    assert kiwoom.calls == [("005930", bars[4].date, TODAY), ("005930", BACKFILL_START, TODAY)]
    assert result.row_count == 9
    assert bars[4].date not in [row.date for row in _stored(session, symbol_id)]


def test_collect_zero_stored_close_reloads_only_when_it_changes(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    bars = _bars(6, close=0.0)  # 기준 날짜의 종가가 0이다
    kiwoom = FakeSource("kiwoom", {"005930": bars})
    _register(monkeypatch, config, kiwoom)
    _add_symbol(session, Market.KR, "005930")
    prices.collect(context, Market.KR, TODAY)
    kiwoom.calls.clear()

    prices.collect(context, Market.KR, TODAY)
    assert len(kiwoom.calls) == 1  # 0에서 0은 바뀐 것이 아니다

    kiwoom.bars["005930"] = [dataclasses.replace(bars[0], close=5.0)] + bars[1:]
    kiwoom.calls.clear()
    prices.collect(context, Market.KR, TODAY)
    assert len(kiwoom.calls) == 2  # 0에서 다른 값이 되면 전체를 다시 받는다


@pytest.mark.parametrize(
    ("stored", "new", "expected"),
    [
        (100.0, 100.01, False),  # 정확히 0.01%는 바뀐 것이 아니다
        (100.0, 99.99, False),
        (70000.0, 70007.0, False),
        (0.3, 0.30003, False),
        (100.0, 100.0101, True),
        (70000.0, 70008.0, True),
        (0.0, 0.0, False),
        (0.0, 1.0, True),
    ],
)
def test_changed_boundary_is_stable(stored: float, new: float, expected: bool) -> None:
    assert prices._changed(stored, new) is expected


def test_collect_unregistered_price_source_fails_the_symbol(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    yahoo = FakeSource("yahoo", {"AAPL": _bars(10)})
    _register(monkeypatch, config, yahoo)
    symbol_id = _add_symbol(session, Market.US, "AAPL", price_source="yahooo")  # 오타

    with caplog.at_level(logging.WARNING, logger="alpha_desk.collectors.prices"):
        result = prices.collect(context, Market.US, TODAY)

    assert result == JobResult(failed_targets=("US:AAPL",))
    assert yahoo.calls == []
    assert _stored(session, symbol_id) == []
    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    assert "US:AAPL" in record.getMessage() and "yahooo" in record.getMessage()


def test_merge_results_keeps_a_target_once() -> None:
    bars = JobResult(failed_targets=("KR:005930", "KR:000660"), error_kind=ErrorKind.TEMPORARY)
    flows = JobResult(failed_targets=("KR:000660", "KR:035420"), error_kind=ErrorKind.AUTH)
    assert merge_results(bars, flows) == JobResult(
        failed_targets=("KR:005930", "KR:000660", "KR:035420"), error_kind=ErrorKind.AUTH
    )


def test_merge_results_error_kind_order() -> None:
    def kind(*kinds: ErrorKind | None) -> ErrorKind | None:
        return merge_results(*(JobResult(error_kind=kind) for kind in kinds)).error_kind

    assert kind(ErrorKind.NOT_SUPPORTED, None, ErrorKind.TEMPORARY) == ErrorKind.TEMPORARY
    assert kind(ErrorKind.TEMPORARY, ErrorKind.AUTH) == ErrorKind.AUTH
    assert kind(ErrorKind.AUTH, ErrorKind.FORMAT_CHANGED) == ErrorKind.FORMAT_CHANGED
    assert kind(None, ErrorKind.NOT_SUPPORTED) == ErrorKind.NOT_SUPPORTED
    assert kind(None, None) is None


def test_years_before_leap_day() -> None:
    assert years_before(dt.date(2024, 2, 29), 5) == dt.date(2019, 2, 28)  # 평년에는 2월 29일이 없다
    assert years_before(dt.date(2024, 2, 29), 4) == dt.date(2020, 2, 29)
    assert years_before(dt.date(2026, 12, 24), 5) == dt.date(2021, 12, 24)


def test_trailing_return_uses_close_days_before_last() -> None:
    closes = [100.0 + index for index in range(30)]  # 마지막이 129, 20개 앞이 109
    assert trailing_return(closes, 20) == pytest.approx((129 / 109 - 1) * 100)
    # 정확히 `days + 1`개면 처음 값이 기준이다
    assert trailing_return([100.0, 105.0, 110.0], 2) == pytest.approx(10.0)
    assert trailing_return([200.0, 150.0], 1) == pytest.approx(-25.0)
    assert trailing_return((50.0, 50.0), 1) == 0.0


def test_trailing_return_without_enough_closes_is_none() -> None:
    assert trailing_return([100.0, 105.0], 2) is None  # `days`개뿐이다
    assert trailing_return([100.0] * 20, 20) is None
    assert trailing_return([100.0], 1) is None
    assert trailing_return([], 20) is None
    assert trailing_return([100.0, 105.0], 0) is None  # 기간은 1일 이상이다


def test_trailing_return_with_non_positive_base_is_none() -> None:
    assert trailing_return([0.0, 105.0], 1) is None
    assert trailing_return([-1.0, 105.0], 1) is None
    # 기준이 아닌 종가가 0이어도 계산한다
    assert trailing_return([100.0, 0.0, 110.0], 2) == pytest.approx(10.0)
    assert trailing_return([100.0, 0.0], 1) == pytest.approx(-100.0)


def test_collect_us_job_success_after_format_changed_switch_records_the_trace(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    today = dt.datetime.now(KST).date()
    kiwoom = FakeSource("kiwoom", {})
    kiwoom.errors["ND:AAPL"] = FormatChangedError(
        "kiwoom", "daily_bars", "종가 없음", raw_response="원본"
    )
    yahoo = FakeSource("yahoo", {"AAPL": _bars(10, end=today)})
    _register(monkeypatch, config, kiwoom, yahoo)
    _add_symbol(session, Market.US, "AAPL")

    Scheduler(context).run_job("collect_us")

    run = session.scalars(select(CollectRun)).one()
    assert (run.status, run.row_count, run.adapter) == (RunStatus.SUCCESS, 10, "kiwoom, yahoo")
    # 실패한 대상은 없다. 이 DB에는 기준 지수가 없어 주도 섹터를 판정하지 않았다는 문구만 남는다
    assert (run.error_kind, run.raw_response, run.error_message) == (
        ErrorKind.FORMAT_CHANGED,
        "원본",
        "판정 안 함: US (지수 일봉 없음)",
    )
