import datetime as dt
import logging
import threading

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from alpha_desk import models, routing, settings
from alpha_desk.collectors import FormatChange, JobContext, JobResult, financials
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    Account,
    AuthError,
    Company,
    Disclosure,
    ErrorKind,
    FinancialItem,
    FiscalPeriod,
    FormatChangedError,
    Market,
    RunStatus,
    SymbolKind,
    TemporaryError,
)
from alpha_desk.scheduler import Scheduler

NOW = dt.datetime(2026, 12, 24, 1, 30, tzinfo=dt.UTC)  # 한국시간 12-24 10:30
FIRST_YEAR = 2021  # 올해 − `backfill.years`의 초기값(5)
LAST_YEAR = 2025
# 분기의 마지막 날 (월, 일). 12월 결산 회사 기준이다
PERIOD_ENDS = {
    FiscalPeriod.Q1: (3, 31),
    FiscalPeriod.Q2: (6, 30),
    FiscalPeriod.Q3: (9, 30),
    FiscalPeriod.Q4: (12, 31),
    FiscalPeriod.FY: (12, 31),
}


class FakeFinancialSource:
    """식별자별로 정해 둔 재무나 오류를 돌려주고, 받은 호출을 적어 두는 가짜 어댑터.

    실제 어댑터처럼 시작 연도 이후 회계연도의 값만 돌려준다.
    """

    def __init__(
        self,
        name: str,
        items: dict[str, list[FinancialItem]],
        companies: dict[str, Company] | None = None,
        available: bool = True,
    ) -> None:
        self.name = name
        self.items = items
        self.companies = companies or {}
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple[str, int]] = []
        self.company_calls: list[tuple[Market, str]] = []
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        return None

    def company(self, market: Market, code: str) -> Company | None:
        self.company_calls.append((market, code))
        return self.companies.get(code)

    def financials(self, corp_id: str, start_year: int) -> list[FinancialItem]:
        self.calls.append((corp_id, start_year))
        if corp_id in self.errors:
            raise self.errors[corp_id]
        return [item for item in self.items.get(corp_id, []) if item.fiscal_year >= start_year]


def _item(
    year: int,
    period: FiscalPeriod,
    value: int,
    account: Account = Account.REVENUE,
    currency: str = "KRW",
) -> FinancialItem:
    month, day = PERIOD_ENDS[period]
    return FinancialItem(
        fiscal_year=year,
        fiscal_period=period,
        period_end=dt.date(year, month, day),
        account=account,
        value=value,
        currency=currency,
    )


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config=config, session_factory=create_session_factory(engine))


def _register(monkeypatch: pytest.MonkeyPatch, config: Config, *fakes: FakeFinancialSource) -> None:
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
    values = {"is_watch": True, "name": code, **values}
    currency = "KRW" if market == Market.KR else "USD"
    symbol = models.Symbol(market=market, code=code, kind=kind, currency=currency, **values)
    session.add(symbol)
    session.commit()
    return symbol.id


def _stored(session: Session, symbol_id: int) -> list[tuple[int, str, str, int]]:
    """저장된 재무의 (회계연도, 회계 기간, 계정, 값). 고유 키 순서다."""
    session.expire_all()
    rows = session.scalars(
        select(models.Financial)
        .where(models.Financial.symbol_id == symbol_id)
        .order_by(
            models.Financial.fiscal_year, models.Financial.fiscal_period, models.Financial.account
        )
    )
    return [(row.fiscal_year, row.fiscal_period, row.account, row.value) for row in rows]


def test_collect_first_load_requests_backfill_years_and_stores_all(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    items = [
        _item(2020, FiscalPeriod.FY, 1),  # 시작 연도보다 앞이라 어댑터가 주지 않는다
        _item(2021, FiscalPeriod.FY, 279_604_799_000_000),  # 32비트 정수를 넘는 값
        _item(2026, FiscalPeriod.Q3, 86_061_700_000_000),
        _item(2026, FiscalPeriod.Q3, -5, Account.NET_INCOME),
    ]
    dart = FakeFinancialSource("dart", {"00126380": items})
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")

    result = financials.collect(context, NOW)

    assert result == JobResult(row_count=3, adapters=("dart",))
    assert dart.calls == [("00126380", FIRST_YEAR)]
    assert dart.company_calls == []  # 식별자가 있으면 찾지 않는다
    assert _stored(session, symbol_id) == [
        (2021, "FY", "revenue", 279_604_799_000_000),
        (2026, "Q3", "net_income", -5),
        (2026, "Q3", "revenue", 86_061_700_000_000),
    ]
    row = session.get_one(models.Financial, (symbol_id, 2026, "Q3", "revenue"))
    assert (row.period_end, row.currency, row.source) == (dt.date(2026, 9, 30), "KRW", "dart")


def test_collect_start_year_follows_setting_and_korean_date(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeFinancialSource("dart", {})
    _register(monkeypatch, config, dart)
    _add_symbol(session, "005930", dart_corp_code="00126380")
    settings.put(session, "backfill.years", 3)
    session.commit()

    # UTC로는 2026년이지만 한국 날짜로는 2027년 1월 1일이다
    now = dt.datetime(2026, 12, 31, 15, 30, tzinfo=dt.UTC)
    assert financials.collect(context, now) == JobResult(adapters=("dart",))
    assert dart.calls == [("00126380", 2024)]


def test_collect_again_starts_last_year_and_overwrites(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    items = [
        _item(2024, FiscalPeriod.FY, 100),
        _item(2025, FiscalPeriod.FY, 200),
        _item(2026, FiscalPeriod.Q1, 300),
    ]
    dart = FakeFinancialSource("dart", {"00126380": items})
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")
    assert financials.collect(context, NOW).row_count == 3

    # 정정 공시로 지난해 값이 바뀌고 새 분기가 생겼다
    items[1] = _item(2025, FiscalPeriod.FY, 250)
    items.append(_item(2026, FiscalPeriod.Q2, 400))
    result = financials.collect(context, NOW)

    # 지난해부터 받은 세 행을 저장했다. 범위 밖인 2024년 행은 그대로다
    assert result == JobResult(row_count=3, adapters=("dart",))
    assert dart.calls == [("00126380", FIRST_YEAR), ("00126380", LAST_YEAR)]
    assert _stored(session, symbol_id) == [
        (2024, "FY", "revenue", 100),
        (2025, "FY", "revenue", 250),
        (2026, "Q1", "revenue", 300),
        (2026, "Q2", "revenue", 400),
    ]


def test_collect_overwrites_period_end_currency_and_source(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    edgar = FakeFinancialSource("edgar", {"0000320193": [_item(2026, FiscalPeriod.Q1, 7)]})
    _register(monkeypatch, config, edgar)
    symbol_id = _add_symbol(session, "AAPL", Market.US, sec_cik="0000320193")
    key = {"symbol_id": symbol_id, "fiscal_year": 2026, "fiscal_period": "Q1", "account": "revenue"}
    session.add(
        models.Financial(
            **key, period_end=dt.date(2025, 12, 27), value=1, currency="USD", source="old"
        )
    )
    session.commit()

    assert financials.collect(context, NOW) == JobResult(row_count=1, adapters=("edgar",))
    session.expire_all()
    row = session.get_one(models.Financial, (symbol_id, 2026, "Q1", "revenue"))
    assert (row.period_end, row.value, row.currency, row.source) == (
        dt.date(2026, 3, 31),
        7,
        "KRW",
        "edgar",
    )


def test_collect_deletes_stale_rows_in_received_range_only(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    quarters = [FiscalPeriod.Q1, FiscalPeriod.Q2, FiscalPeriod.Q3]
    items = [
        _item(2024, FiscalPeriod.Q1, 10),
        _item(2024, FiscalPeriod.FY, 40),
        *[_item(2025, period, 100) for period in quarters],
        *[_item(2025, period, 5, Account.NET_INCOME) for period in quarters],
    ]
    dart = FakeFinancialSource("dart", {"00126380": items})
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")
    other_id = _add_symbol(session, "000660", dart_corp_code="00164779")
    dart.items["00164779"] = [_item(2025, FiscalPeriod.Q1, 1)]
    assert financials.collect(context, NOW).row_count == 9

    # 이제 2025년은 연간 값만 온다(매출만). 분기 행과 순이익 행은 새 결과에 없다
    dart.items["00126380"] = [_item(2024, FiscalPeriod.FY, 40), _item(2025, FiscalPeriod.FY, 400)]
    result = financials.collect(context, NOW)

    assert result == JobResult(row_count=2, adapters=("dart",))  # 다른 종목 1건과 이 종목 1건
    # 받은 범위(2025년 이후)의 옛 행만 지운다. 2024년의 Q1은 범위 밖이라 남는다
    assert _stored(session, symbol_id) == [
        (2024, "FY", "revenue", 40),
        (2024, "Q1", "revenue", 10),
        (2025, "FY", "revenue", 400),
    ]
    assert _stored(session, other_id) == [(2025, "Q1", "revenue", 1)]  # 다른 종목은 지우지 않는다


def test_collect_range_starts_at_earliest_received_year_not_start_year(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    # 회계연도가 달력보다 앞서는 회사: 지난해(2025)부터 요청해도 FY2027 값만 올 수 있다
    edgar = FakeFinancialSource("edgar", {"0001045810": [_item(2027, FiscalPeriod.Q3, 9)]})
    _register(monkeypatch, config, edgar)
    symbol_id = _add_symbol(session, "NVDA", Market.US, sec_cik="0001045810")
    key = {"symbol_id": symbol_id, "account": "revenue", "currency": "USD", "source": "edgar"}
    for year, period in ((2025, "Q4"), (2026, "Q2"), (2027, "Q2"), (2028, "Q1")):
        day = dt.date(year - 1, 6, 30)
        session.add(
            models.Financial(**key, fiscal_year=year, fiscal_period=period, period_end=day, value=1)
        )
    session.commit()

    assert financials.collect(context, NOW) == JobResult(row_count=1, adapters=("edgar",))

    assert edgar.calls == [("0001045810", LAST_YEAR)]
    # 받은 결과의 가장 이른 회계연도(2027) 이후만 지운다. 2025, 2026년 행은 남는다
    assert _stored(session, symbol_id) == [
        (2025, "Q4", "revenue", 1),
        (2026, "Q2", "revenue", 1),
        (2027, "Q3", "revenue", 9),
    ]


def test_collect_empty_result_is_success_and_deletes_nothing(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeFinancialSource("dart", {"00126380": [_item(2025, FiscalPeriod.Q1, 100)]})
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")
    empty_id = _add_symbol(session, "000660", dart_corp_code="00164779")  # 재무가 없는 회사
    assert financials.collect(context, NOW) == JobResult(row_count=1, adapters=("dart",))

    dart.items.clear()
    result = financials.collect(context, NOW)

    assert result == JobResult(adapters=("dart",))  # 실패가 아니다
    assert _stored(session, symbol_id) == [(2025, "Q1", "revenue", 100)]
    assert _stored(session, empty_id) == []
    # 재무가 없는 종목은 다음에도 처음처럼 받는다
    assert dart.calls[2:] == [("00126380", LAST_YEAR), ("00164779", FIRST_YEAR)]


def test_collect_duplicate_keys_in_response_keep_the_last(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    items = [_item(2026, FiscalPeriod.Q1, 1), _item(2026, FiscalPeriod.Q1, 2)]
    dart = FakeFinancialSource("dart", {"00126380": items})
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")

    assert financials.collect(context, NOW) == JobResult(row_count=1, adapters=("dart",))
    assert _stored(session, symbol_id) == [(2026, "Q1", "revenue", 2)]


def test_collect_fills_missing_identifier_and_keeps_name(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    edgar = FakeFinancialSource(
        "edgar",
        {"0000320193": [_item(2026, FiscalPeriod.Q1, 7, currency="USD")]},
        companies={"AAPL": Company(name="Apple Inc.", identifier="0000320193")},
    )
    _register(monkeypatch, config, edgar)
    symbol_id = _add_symbol(session, "AAPL", Market.US, name="애플")

    assert financials.collect(context, NOW).row_count == 1
    assert financials.collect(context, NOW).row_count == 1

    assert edgar.company_calls == [(Market.US, "AAPL")]  # 저장한 뒤에는 다시 찾지 않는다
    session.expire_all()
    symbol = session.get_one(models.Symbol, symbol_id)
    assert (symbol.sec_cik, symbol.dart_corp_code, symbol.name) == ("0000320193", None, "애플")


def test_collect_keeps_found_identifier_when_financials_fail(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeFinancialSource(
        "dart", {}, companies={"005930": Company(name="삼성전자", identifier="00126380")}
    )
    dart.errors["00126380"] = TemporaryError("dart", "financials", "시간 초과")
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930")

    assert financials.collect(context, NOW).failed_targets == ("KR:005930",)
    session.expire_all()
    assert session.get_one(models.Symbol, symbol_id).dart_corp_code == "00126380"


def test_collect_skips_symbol_without_identifier_and_logs(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    dart = FakeFinancialSource("dart", {"00126380": [_item(2026, FiscalPeriod.Q1, 1)]})
    _register(monkeypatch, config, dart)
    unknown_id = _add_symbol(session, "999999")
    known_id = _add_symbol(session, "005930", dart_corp_code="00126380")

    with caplog.at_level(logging.INFO, logger="alpha_desk.collectors.financials"):
        result = financials.collect(context, NOW)

    assert result == JobResult(row_count=1, adapters=("dart",))  # 실패로 치지 않는다
    assert "재무 KR:999999 건너뜀: 기업 식별자를 찾지 못했습니다" in caplog.text
    assert dart.calls == [("00126380", FIRST_YEAR)]
    assert _stored(session, unknown_id) == [] and len(_stored(session, known_id)) == 1


def test_collect_targets_active_watch_stocks_of_both_markets(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeFinancialSource("dart", {})
    edgar = FakeFinancialSource("edgar", {})
    _register(monkeypatch, config, dart, edgar)
    _add_symbol(session, "005930", dart_corp_code="1")
    _add_symbol(session, "069500", kind=SymbolKind.ETF, dart_corp_code="2")
    _add_symbol(session, "KOSPI", kind=SymbolKind.INDEX, dart_corp_code="3")
    _add_symbol(session, "000660", is_active=False, dart_corp_code="4")
    _add_symbol(session, "035420", is_watch=False, dart_corp_code="5")
    _add_symbol(session, "AAPL", Market.US, sec_cik="6")
    _add_symbol(session, "SPY", Market.US, kind=SymbolKind.ETF, sec_cik="7")

    assert financials.collect(context, NOW) == JobResult(adapters=("dart", "edgar"))

    assert [corp_id for corp_id, _ in dart.calls] == ["1"]
    assert [corp_id for corp_id, _ in edgar.calls] == ["6"]


def test_collect_one_symbol_failure_keeps_the_rest(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeFinancialSource(
        "dart",
        {
            "00000001": [_item(2026, FiscalPeriod.Q1, 1)],
            "00000002": [_item(2026, FiscalPeriod.Q1, 2)],
        },
    )
    dart.errors["00000002"] = AuthError("dart", "financials", "등록되지 않은 키입니다")
    edgar = FakeFinancialSource("edgar", {"0000320193": [_item(2026, FiscalPeriod.Q1, 3)]})
    _register(monkeypatch, config, dart, edgar)
    first_id = _add_symbol(session, "000010", dart_corp_code="00000001")
    failed_id = _add_symbol(session, "000020", dart_corp_code="00000002")
    us_id = _add_symbol(session, "AAPL", Market.US, sec_cik="0000320193")
    stale = models.Financial(
        symbol_id=failed_id,
        fiscal_year=2026,
        fiscal_period="Q1",
        account="revenue",
        period_end=dt.date(2026, 3, 31),
        value=99,
        currency="KRW",
        source="dart",
    )
    session.add(stale)
    session.commit()

    result = financials.collect(context, NOW)

    assert result == JobResult(
        row_count=2,
        failed_targets=("KR:000020",),
        adapters=("dart", "edgar"),
        error_kind=ErrorKind.AUTH,
    )
    assert len(_stored(session, first_id)) == 1 and len(_stored(session, us_id)) == 1
    assert _stored(session, failed_id) == [(2026, "Q1", "revenue", 99)]  # 저장된 값은 그대로다


def test_collect_format_changed_keeps_raw_response(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    edgar = FakeFinancialSource("edgar", {})
    edgar.errors["0000320193"] = FormatChangedError(
        "edgar", "financials", "facts 없음", raw_response='{"cik": 320193}'
    )
    _register(monkeypatch, config, edgar)
    _add_symbol(session, "AAPL", Market.US, sec_cik="0000320193")

    result = financials.collect(context, NOW)

    assert (result.error_kind, result.raw_response) == (
        ErrorKind.FORMAT_CHANGED,
        '{"cik": 320193}',
    )
    assert result.failed_targets == ("US:AAPL",)
    assert result.format_changes == (FormatChange("edgar", "facts 없음"),)


def test_collect_switch_on_format_changed_keeps_the_trace(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    edgar = FakeFinancialSource("edgar", {})
    edgar.errors["0000320193"] = FormatChangedError(
        "edgar", "financials", "facts 없음", raw_response="원본"
    )
    other = FakeFinancialSource(
        "other", {"0000320193": [_item(2026, FiscalPeriod.Q1, 1, currency="USD")]}
    )
    _register(monkeypatch, config, edgar, other)
    symbol_id = _add_symbol(session, "AAPL", Market.US, sec_cik="0000320193")
    settings.put(session, "route.financials", {"US": ["edgar", "other"]})
    session.commit()

    result = financials.collect(context, NOW)

    # 뒤 어댑터가 성공해 실패 대상은 없지만 형식 변경은 남는다
    assert result == JobResult(
        row_count=1,
        adapters=("edgar", "other"),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response="원본",
        format_changes=(FormatChange("edgar", "facts 없음"),),
    )
    assert len(_stored(session, symbol_id)) == 1


def test_collect_skips_market_without_available_adapter(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeFinancialSource("dart", {}, available=False)
    edgar = FakeFinancialSource("edgar", {"6": [_item(2026, FiscalPeriod.Q1, 3)]})
    _register(monkeypatch, config, dart, edgar)
    _add_symbol(session, "005930")
    _add_symbol(session, "AAPL", Market.US, sec_cik="6")

    # 미설정인 시장만 건너뛴다. 실패가 아니다
    assert financials.collect(context, NOW) == JobResult(row_count=1, adapters=("edgar",))
    assert dart.calls == [] and dart.company_calls == []


def test_financials_job_records_collect_run(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    this_year = dt.datetime.now(dt.UTC).year
    dart = FakeFinancialSource("dart", {"1": [_item(this_year, FiscalPeriod.Q1, 1)]})
    edgar = FakeFinancialSource("edgar", {})
    edgar.errors["2"] = TemporaryError("edgar", "financials", "HTTP 429")
    _register(monkeypatch, config, dart, edgar)
    _add_symbol(session, "005930", dart_corp_code="1")
    _add_symbol(session, "AAPL", Market.US, sec_cik="2")

    Scheduler(context).run_job("financials")

    session.expire_all()
    run = session.scalars(select(models.CollectRun)).one()
    assert (run.job, run.status, run.row_count, run.adapter, run.error_kind) == (
        "financials",
        RunStatus.FAILED,
        1,
        "dart, edgar",
        ErrorKind.TEMPORARY,
    )
    assert run.error_message == "실패한 대상: US:AAPL"


def test_collect_only_new_skips_symbols_with_rows(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeFinancialSource(
        "dart", {"1": [_item(2025, FiscalPeriod.Q1, 1)], "2": [_item(2025, FiscalPeriod.Q1, 2)]}
    )
    edgar = FakeFinancialSource("edgar", {"3": [_item(2025, FiscalPeriod.Q1, 3, currency="USD")]})
    _register(monkeypatch, config, dart, edgar)
    _add_symbol(session, "005930", dart_corp_code="1")
    assert financials.collect(context, NOW).row_count == 1
    new_kr = _add_symbol(session, "000660", dart_corp_code="2")
    new_us = _add_symbol(session, "AAPL", Market.US, sec_cik="3")
    dart.calls.clear()

    # 재무가 없는 두 종목만 처음 적재 범위로 받는다
    result = financials.collect(context, NOW, only_new=True)
    assert result == JobResult(row_count=2, adapters=("dart", "edgar"))
    assert dart.calls == [("2", FIRST_YEAR)] and edgar.calls == [("3", FIRST_YEAR)]
    assert len(_stored(session, new_kr)) == 1 and len(_stored(session, new_us)) == 1

    # 받을 종목이 없으면 아무것도 부르지 않는다. 전체 실행은 전처럼 모두 받는다
    assert financials.collect(context, NOW, only_new=True) == JobResult()
    assert len(dart.calls) == 1
    assert financials.collect(context, NOW).row_count == 3
    assert [corp_id for corp_id, _ in dart.calls[1:]] == ["1", "2"]


def test_financials_job_run_now_passes_only_new(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    this_year = dt.datetime.now(dt.UTC).year
    dart = FakeFinancialSource(
        "dart",
        {"1": [_item(this_year, FiscalPeriod.Q1, 1)], "2": [_item(this_year, FiscalPeriod.Q1, 2)]},
    )
    _register(monkeypatch, config, dart)
    _add_symbol(session, "005930", dart_corp_code="1")
    scheduler = Scheduler(context)
    scheduler.run_job("financials")  # 정기 실행은 전 종목이다
    _add_symbol(session, "000660", dart_corp_code="2")
    dart.calls.clear()

    scheduler.run_now("financials", only_new=True)  # 종목 등록 뒤의 실행
    assert [corp_id for corp_id, _ in dart.calls] == ["2"]
    scheduler.run_now("financials")  # 수집 상태 화면의 "지금 실행"
    assert [corp_id for corp_id, _ in dart.calls] == ["2", "1", "2"]

    session.expire_all()
    runs = session.scalars(select(models.CollectRun).order_by(models.CollectRun.id)).all()
    # 이력에는 모두 같은 작업 이름으로 남는다
    assert [(run.job, run.status, run.row_count) for run in runs] == [
        ("financials", RunStatus.SUCCESS, 1),
        ("financials", RunStatus.SUCCESS, 1),
        ("financials", RunStatus.SUCCESS, 2),
    ]


def test_disclosures_and_financials_jobs_run_together_without_errors(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    """공시와 재무 작업을 스레드 둘에서 함께 돌린다. 둘 다 같은 종목의 식별자를 채우려 한다."""
    this_year = dt.datetime.now(dt.UTC).year
    barrier = threading.Barrier(2, timeout=5)

    class Source(FakeFinancialSource):
        def company(self, market: Market, code: str) -> Company | None:
            if code == "000000":
                barrier.wait()  # 두 작업이 첫 종목의 기업 조회에서 만난 뒤 함께 나아간다
            return super().company(market, code)

        def disclosures(self, corp_id: str, since: dt.datetime) -> list[Disclosure]:
            return [
                Disclosure(
                    source_id=f"{corp_id}-{number}",
                    title="주요사항보고서",
                    form_type=None,
                    filed_at=dt.datetime.now(dt.UTC),
                    url=f"https://example.com/{corp_id}/{number}",
                )
                for number in range(3)
            ]

    codes = [f"{number:06d}" for number in range(8)]
    dart = Source(
        "dart",
        {f"C{code}": [_item(this_year, FiscalPeriod.Q1, 1)] for code in codes},
        {code: Company(name=code, identifier=f"C{code}") for code in codes},
    )
    _register(monkeypatch, config, dart)
    symbol_ids = [_add_symbol(session, code) for code in codes]
    scheduler = Scheduler(context)

    threads = [
        threading.Thread(target=scheduler.run_job, args=(job,))
        for job in ("disclosures_kr", "financials")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)

    session.expire_all()
    runs = session.scalars(select(models.CollectRun).order_by(models.CollectRun.job)).all()
    assert [(run.job, run.status, run.row_count, run.error_message) for run in runs] == [
        ("disclosures_kr", RunStatus.SUCCESS, 24, None),
        ("financials", RunStatus.SUCCESS, 8, None),
    ]
    for code, symbol_id in zip(codes, symbol_ids, strict=True):
        assert session.get_one(models.Symbol, symbol_id).dart_corp_code == f"C{code}"
        assert len(_stored(session, symbol_id)) == 1
