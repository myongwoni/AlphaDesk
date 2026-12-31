import datetime as dt
import logging

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from alpha_desk import routing, settings
from alpha_desk.collectors import FormatChange, JobContext, JobResult, flows
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    DailyBar,
    ErrorKind,
    FormatChangedError,
    InvestorFlow,
    Market,
    RunStatus,
    SymbolKind,
    TemporaryError,
)
from alpha_desk.models import CollectRun, InvestorFlowDaily, Symbol, SymbolCode
from alpha_desk.scheduler import KST, Scheduler

TODAY = dt.date(2026, 12, 24)
BACKFILL_START = dt.date(2021, 12, 24)  # 초기값인 5년 전


class FakeFlowSource:
    """코드별로 정해 둔 수급이나 오류를 돌려주고, 받은 호출을 적어 두는 가짜 어댑터."""

    def __init__(
        self, name: str, flows: dict[str, list[InvestorFlow]], available: bool = True
    ) -> None:
        self.name = name
        self.flows = flows
        self.errors: dict[str, Exception] = {}
        self.bar_errors: dict[str, Exception] = {}  # 일봉도 함께 실패하게 할 때 쓴다
        self.calls: list[tuple[str, dt.date, dt.date]] = []
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        return None

    def daily_bars(
        self, market: Market, kind: SymbolKind, code: str, start: dt.date, end: dt.date
    ) -> list[DailyBar]:
        # 국내 수집 작업이 수급보다 먼저 일봉을 부른다. 일봉은 test_prices에서 본다
        if code in self.bar_errors:
            raise self.bar_errors[code]
        return [DailyBar(date=end, open=1.0, high=1.0, low=1.0, close=1.0, volume=1)]

    def investor_flows(self, code: str, start: dt.date, end: dt.date) -> list[InvestorFlow]:
        self.calls.append((code, start, end))
        if code in self.errors:
            raise self.errors[code]
        return [flow for flow in self.flows.get(code, []) if start <= flow.date <= end]


def _flows(count: int, end: dt.date = TODAY) -> list[InvestorFlow]:
    """`end`까지의 평일 `count`개. 금액은 날마다 달라진다."""
    days: list[dt.date] = []
    day = end
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= dt.timedelta(days=1)
    return [
        InvestorFlow(
            date=day,
            foreign_net=1_000_000 * (i + 1),
            institution_net=-2_000_000 * (i + 1),
            individual_net=1_000_000 * (i + 1),
        )
        for i, day in enumerate(reversed(days))
    ]


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config=config, session_factory=create_session_factory(engine))


def _register(monkeypatch: pytest.MonkeyPatch, config: Config, *fakes: FakeFlowSource) -> None:
    factories = [lambda _config, fake=fake: fake for fake in fakes]
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", factories)
    routing.register_adapters(config)


def _add_symbol(
    session: Session,
    code: str,
    market: Market = Market.KR,
    kind: SymbolKind = SymbolKind.STOCK,
    **values: object,
) -> int:
    values = {"is_watch": True, **values}
    currency = "KRW" if market == Market.KR else "USD"
    symbol = Symbol(market=market, code=code, name=code, kind=kind, currency=currency, **values)
    session.add(symbol)
    session.commit()
    return symbol.id


def _stored(session: Session, symbol_id: int) -> list[InvestorFlowDaily]:
    session.expire_all()
    return list(
        session.scalars(
            select(InvestorFlowDaily)
            .where(InvestorFlowDaily.symbol_id == symbol_id)
            .order_by(InvestorFlowDaily.date)
        )
    )


def test_collect_first_load_requests_backfill_and_stores_what_comes(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeFlowSource("kiwoom", {"005930": _flows(10)})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, "005930")

    result = flows.collect(context, TODAY)

    assert result == JobResult(row_count=10, adapters=("kiwoom",))
    assert kiwoom.calls == [("005930", BACKFILL_START, TODAY)]
    rows = _stored(session, symbol_id)
    assert [row.date for row in rows] == [flow.date for flow in kiwoom.flows["005930"]]
    last = rows[-1]
    assert (last.foreign_net, last.institution_net, last.individual_net) == (
        10_000_000,
        -20_000_000,
        10_000_000,
    )


def test_collect_incremental_starts_at_last_stored_date_and_overwrites_it(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    all_flows = _flows(12)
    kiwoom = FakeFlowSource("kiwoom", {"005930": all_flows[:10]})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, "005930")
    flows.collect(context, all_flows[9].date)
    # 마지막 저장일의 값은 장중에 받은 잠정치였고, 확정치가 다르게 온다
    final = InvestorFlow(
        date=all_flows[9].date, foreign_net=777, institution_net=-888, individual_net=111
    )
    kiwoom.flows["005930"] = all_flows[:9] + [final] + all_flows[10:]
    kiwoom.calls.clear()

    result = flows.collect(context, TODAY)

    assert kiwoom.calls == [("005930", all_flows[9].date, TODAY)]  # 마지막 저장일을 포함한다
    assert result == JobResult(row_count=3, adapters=("kiwoom",))
    rows = _stored(session, symbol_id)
    assert [row.date for row in rows] == [flow.date for flow in all_flows]
    assert (rows[9].foreign_net, rows[9].institution_net, rows[9].individual_net) == (
        777,
        -888,
        111,
    )


def test_collect_up_to_date_symbol_requests_the_last_date_again(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeFlowSource("kiwoom", {"005930": _flows(10)})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, "005930")
    flows.collect(context, TODAY)
    kiwoom.calls.clear()

    result = flows.collect(context, TODAY)

    assert result == JobResult(row_count=1, adapters=("kiwoom",))
    assert kiwoom.calls == [("005930", TODAY, TODAY)]
    assert len(_stored(session, symbol_id)) == 10


def test_collect_empty_response_is_not_a_failure(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeFlowSource("kiwoom", {})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, "005930")

    result = flows.collect(context, TODAY)

    assert result == JobResult(adapters=("kiwoom",))  # 휴일 등으로 받은 것이 없을 수 있다
    assert _stored(session, symbol_id) == []


def test_collect_one_symbol_failure_keeps_the_rest_going(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeFlowSource("kiwoom", {"005930": _flows(10), "035420": _flows(8)})
    kiwoom.errors["000660"] = FormatChangedError(
        "kiwoom", "investor_flows", "외국인 항목 없음", raw_response='{"stk_invsr_orgn": [{}]}'
    )
    _register(monkeypatch, config, kiwoom)
    first = _add_symbol(session, "005930")
    broken = _add_symbol(session, "000660")
    last = _add_symbol(session, "035420")

    result = flows.collect(context, TODAY)

    assert result == JobResult(
        row_count=18,
        failed_targets=("KR:000660",),
        adapters=("kiwoom",),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response='{"stk_invsr_orgn": [{}]}',
        format_changes=(FormatChange("kiwoom", "외국인 항목 없음"),),
    )
    assert (len(_stored(session, first)), len(_stored(session, last))) == (10, 8)
    assert _stored(session, broken) == []


def test_collect_moves_to_next_adapter_on_error(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    kiwoom = FakeFlowSource("kiwoom", {})
    kiwoom.errors["005930"] = TemporaryError("kiwoom", "investor_flows", "시간 초과")
    other = FakeFlowSource("other", {"A005930": _flows(10)})
    _register(monkeypatch, config, kiwoom, other)
    symbol_id = _add_symbol(session, "005930")
    # 제공자 코드가 공통 코드와 다르면 `symbol_code`의 것을 넘긴다
    session.add(SymbolCode(symbol_id=symbol_id, adapter="other", code="A005930"))
    settings.put(session, "route.investor_flows", {"KR": ["kiwoom", "other"]})
    session.commit()

    with caplog.at_level(logging.WARNING, logger="alpha_desk.collectors.flows"):
        result = flows.collect(context, TODAY)

    assert result == JobResult(row_count=10, adapters=("kiwoom", "other"))  # 실패로 치지 않는다
    assert [call[0] for call in other.calls] == ["A005930"]
    assert len(_stored(session, symbol_id)) == 10
    (record,) = caplog.records  # 넘어간 흔적을 남긴다
    message = record.getMessage()
    assert "KR:005930" in message and "kiwoom" in message and "시간 초과" in message


def test_collect_switch_on_format_changed_keeps_the_trace(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeFlowSource("kiwoom", {})
    kiwoom.errors["005930"] = FormatChangedError(
        "kiwoom", "investor_flows", "외국인 항목 없음", raw_response="원본"
    )
    other = FakeFlowSource("other", {"005930": _flows(10)})
    _register(monkeypatch, config, kiwoom, other)
    symbol_id = _add_symbol(session, "005930")
    settings.put(session, "route.investor_flows", {"KR": ["kiwoom", "other"]})
    session.commit()

    result = flows.collect(context, TODAY)

    # 뒤 어댑터가 성공해 실패 대상은 없지만 형식 변경의 종류와 원본 응답은 남는다
    assert result == JobResult(
        row_count=10,
        adapters=("kiwoom", "other"),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response="원본",
        format_changes=(FormatChange("kiwoom", "외국인 항목 없음"),),
    )
    assert len(_stored(session, symbol_id)) == 10


def test_collect_targets_active_kr_watch_stocks_only(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeFlowSource("kiwoom", {})
    _register(monkeypatch, config, kiwoom)
    _add_symbol(session, "005930")
    _add_symbol(session, "069500", kind=SymbolKind.ETF)  # 주식이 아니다
    _add_symbol(session, "KOSPI", kind=SymbolKind.INDEX, is_watch=False)
    _add_symbol(session, "000660", is_active=False)  # 꺼진 관심종목
    _add_symbol(session, "035420", is_watch=False)  # 관심종목이 아니다
    _add_symbol(session, "AAPL", market=Market.US)  # 다른 시장

    flows.collect(context, TODAY)

    assert [call[0] for call in kiwoom.calls] == ["005930"]


def test_collect_without_available_adapter_skips(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeFlowSource("kiwoom", {"005930": _flows(10)}, available=False)
    _register(monkeypatch, config, kiwoom)
    _add_symbol(session, "005930")

    result = flows.collect(context, TODAY)

    assert result == JobResult()  # 미설정은 실패가 아니다
    assert kiwoom.calls == []


def test_collect_unexpected_exception_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    kiwoom = FakeFlowSource("kiwoom", {})
    kiwoom.errors["005930"] = RuntimeError("터짐")
    _register(monkeypatch, config, kiwoom)
    _add_symbol(session, "005930")

    with pytest.raises(RuntimeError):
        flows.collect(context, TODAY)


def test_collect_kr_job_collects_flows_after_prices(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    today = dt.datetime.now(KST).date()
    kiwoom = FakeFlowSource("kiwoom", {"005930": _flows(10, end=today)})
    _register(monkeypatch, config, kiwoom)
    symbol_id = _add_symbol(session, "005930")

    Scheduler(context).run_job("collect_kr")

    assert len(_stored(session, symbol_id)) == 10
    assert kiwoom.calls[0][2] == today
    run = session.scalars(select(CollectRun)).one()
    # 일봉 1건과 수급 10건이 합쳐져 남는다
    assert (run.job, run.status, run.row_count, run.adapter) == (
        "collect_kr",
        RunStatus.SUCCESS,
        11,
        "kiwoom",
    )


def test_collect_kr_job_lists_a_target_once_when_bars_and_flows_both_fail(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    today = dt.datetime.now(KST).date()
    kiwoom = FakeFlowSource("kiwoom", {"035420": _flows(3, end=today)})
    kiwoom.bar_errors["005930"] = TemporaryError("kiwoom", "daily_bars", "시간 초과")
    kiwoom.errors["005930"] = FormatChangedError(
        "kiwoom", "investor_flows", "외국인 항목 없음", raw_response="원본"
    )
    _register(monkeypatch, config, kiwoom)
    _add_symbol(session, "005930")
    _add_symbol(session, "035420")

    Scheduler(context).run_job("collect_kr")

    run = session.scalars(select(CollectRun)).one()
    # 성공한 종목의 일봉 1건과 수급 3건. 실패 대상은 한 번만, 오류 종류는 형식 변경이 앞선다
    assert (run.status, run.row_count, run.adapter) == (RunStatus.FAILED, 4, "kiwoom")
    # 둘째 줄은 이 DB에 기준 지수가 없어 주도 섹터를 판정하지 않았다는 문구다
    assert run.error_message.splitlines() == [
        "실패한 대상: KR:005930",
        "판정 안 함: KR (지수 일봉 없음)",
    ]
    assert (run.error_kind, run.raw_response) == (ErrorKind.FORMAT_CHANGED, "원본")
