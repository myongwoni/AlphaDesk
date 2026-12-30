import datetime as dt
import logging

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from alpha_desk import models, routing, settings
from alpha_desk.collectors import FormatChange, JobContext, JobResult, macro
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    AuthError,
    ErrorKind,
    FormatChangedError,
    MacroDisplay,
    MacroFrequency,
    MacroPoint,
    RunStatus,
    TemporaryError,
)
from alpha_desk.scheduler import Scheduler
from alpha_desk.seed import seed

NOW = dt.datetime(2026, 12, 24, 9, 0, tzinfo=dt.UTC)  # 한국시간 12-24 18:00
TODAY = dt.date(2026, 12, 24)
BACKFILL_START = dt.date(2021, 12, 24)  # 오늘 − `backfill.years`의 초기값(5)


class FakeMacroSource:
    """코드별로 정해 둔 값이나 오류를 돌려주고, 받은 호출을 적어 두는 가짜 어댑터.

    실제 어댑터처럼 요청한 기간 안의 값만 돌려준다.
    """

    def __init__(self, name: str, available: bool = True) -> None:
        self.name = name
        self.points: dict[str, list[MacroPoint]] = {}
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple[str, dt.date, dt.date]] = []
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        return None

    def macro_points(self, code: str, start: dt.date, end: dt.date) -> list[MacroPoint]:
        self.calls.append((code, start, end))
        if code in self.errors:
            raise self.errors[code]
        return [point for point in self.points.get(code, []) if start <= point.date <= end]


class FakeOther:
    """거시지표를 주지 않는 어댑터."""

    name = "bls"

    def available(self) -> bool:
        return True

    def check(self) -> None:
        return None


def _point(day: dt.date, value: float) -> MacroPoint:
    return MacroPoint(date=day, value=value)


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config=config, session_factory=create_session_factory(engine))


def _register(monkeypatch: pytest.MonkeyPatch, config: Config, *fakes: object) -> None:
    factories = [lambda _config, fake=fake: fake for fake in fakes]
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", factories)
    routing.register_adapters(config)


def _add_series(
    session: Session,
    code: str,
    adapter: str = "ecos",
    order: int = 1,
    frequency: MacroFrequency = MacroFrequency.DAILY,
    **values: object,
) -> int:
    series = models.MacroSeries(
        code=code,
        name=code,
        unit="%",
        adapter=adapter,
        source_code=f"src-{code}",
        frequency=frequency,
        display=MacroDisplay.VALUE,
        sort_order=order,
        **values,
    )
    session.add(series)
    session.commit()
    return series.id


def _stored(session: Session, series_id: int) -> list[tuple[dt.date, float]]:
    session.expire_all()
    rows = session.scalars(
        select(models.MacroValue)
        .where(models.MacroValue.series_id == series_id)
        .order_by(models.MacroValue.date)
    )
    return [(row.date, row.value) for row in rows]


def test_collect_first_load_requests_backfill_years_and_stores_all(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    ecos = FakeMacroSource("ecos")
    ecos.points["src-KR_BASE_RATE"] = [
        _point(dt.date(2021, 12, 23), 1.0),  # 시작일보다 앞이라 어댑터가 주지 않는다
        _point(BACKFILL_START, 1.0),
        _point(dt.date(2026, 12, 23), 3.25),
        _point(TODAY, 3.25),
    ]
    _register(monkeypatch, config, ecos)
    series_id = _add_series(session, "KR_BASE_RATE")

    result = macro.collect(context, NOW)

    assert result == JobResult(row_count=3, adapters=("ecos",))
    assert ecos.calls == [("src-KR_BASE_RATE", BACKFILL_START, TODAY)]
    assert _stored(session, series_id) == [
        (BACKFILL_START, 1.0),
        (dt.date(2026, 12, 23), 3.25),
        (TODAY, 3.25),
    ]


def test_collect_range_follows_setting_and_korean_date(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    ecos = FakeMacroSource("ecos")
    _register(monkeypatch, config, ecos)
    _add_series(session, "KR_BASE_RATE")
    settings.put(session, "backfill.years", 3)
    session.commit()

    # UTC로는 12월 31일이지만 한국 날짜로는 2027년 1월 1일이다
    now = dt.datetime(2026, 12, 31, 15, 30, tzinfo=dt.UTC)
    assert macro.collect(context, now) == JobResult(adapters=("ecos",))
    assert ecos.calls == [("src-KR_BASE_RATE", dt.date(2024, 1, 1), dt.date(2027, 1, 1))]


def test_collect_again_keeps_row_count_and_starts_seven_days_before_last(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    ecos = FakeMacroSource("ecos")
    days = [dt.date(2026, 12, day) for day in (10, 11, 14, 15, 16, 17, 18, 21, 22)]
    ecos.points["src-USD_KRW"] = [_point(day, 1400.0 + day.day) for day in days]
    _register(monkeypatch, config, ecos)
    series_id = _add_series(session, "USD_KRW")
    assert macro.collect(context, NOW).row_count == 9

    result = macro.collect(context, NOW)

    # 마지막 저장일(12-22)의 7일 전부터 다시 받는다. 받은 행을 덮어쓰므로 행 수는 그대로다
    assert ecos.calls[1] == ("src-USD_KRW", dt.date(2026, 12, 15), TODAY)
    assert result == JobResult(row_count=6, adapters=("ecos",))
    assert len(_stored(session, series_id)) == 9


def test_collect_overwrites_changed_values_and_adds_new_dates(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    yahoo = FakeMacroSource("yahoo")
    yahoo.points["src-WTI"] = [
        _point(dt.date(2026, 12, 1), 70.0),
        _point(dt.date(2026, 12, 22), 71.0),
        _point(dt.date(2026, 12, 23), 72.5),  # 진행 중인 봉의 값
    ]
    _register(monkeypatch, config, yahoo)
    series_id = _add_series(session, "WTI", adapter="yahoo")
    macro.collect(context, NOW)

    yahoo.points["src-WTI"] = [
        _point(dt.date(2026, 12, 1), 99.0),  # 다시 받는 범위 밖이라 받지 않는다
        _point(dt.date(2026, 12, 22), 71.0),
        _point(dt.date(2026, 12, 23), 73.1),
        _point(TODAY, 74.0),
    ]
    assert macro.collect(context, NOW).row_count == 3

    assert _stored(session, series_id) == [
        (dt.date(2026, 12, 1), 70.0),
        (dt.date(2026, 12, 22), 71.0),
        (dt.date(2026, 12, 23), 73.1),
        (TODAY, 74.0),
    ]


def test_collect_keeps_rows_missing_from_the_new_result(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    ecos = FakeMacroSource("ecos")
    ecos.points["src-KR_BOND_3Y"] = [
        _point(dt.date(2026, 12, 21), 2.9),
        _point(dt.date(2026, 12, 22), 3.0),
    ]
    _register(monkeypatch, config, ecos)
    series_id = _add_series(session, "KR_BOND_3Y")
    macro.collect(context, NOW)

    # 제공자가 한 날을 빠뜨렸다. 받아 둔 값은 지우지 않는다
    ecos.points["src-KR_BOND_3Y"] = [_point(dt.date(2026, 12, 22), 3.0)]
    macro.collect(context, NOW)
    assert [day for day, _ in _stored(session, series_id)] == [
        dt.date(2026, 12, 21),
        dt.date(2026, 12, 22),
    ]
    # 빈 응답이어도 그대로다
    ecos.points["src-KR_BOND_3Y"] = []
    assert macro.collect(context, NOW) == JobResult(adapters=("ecos",))
    assert len(_stored(session, series_id)) == 2


def test_collect_stores_dates_outside_the_requested_range(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    # 월간 지표는 어댑터가 시작일이 든 달의 1일 행(시작일보다 앞)을 돌려준다
    fred = FakeMacroSource("fred")
    received = [_point(dt.date(2021, 12, 1), 280.0), _point(dt.date(2026, 11, 1), 337.0)]
    monkeypatch.setattr(fred, "macro_points", lambda code, start, end: list(received))
    _register(monkeypatch, config, fred)
    series_id = _add_series(session, "US_CPI", adapter="fred", frequency=MacroFrequency.MONTHLY)

    assert macro.collect(context, NOW).row_count == 2
    # 다시 받으면 범위 밖의 행도 새로 넣지 않고 덮어쓴다
    received[0] = _point(dt.date(2021, 12, 1), 281.5)
    assert macro.collect(context, NOW).row_count == 2
    assert _stored(session, series_id) == [
        (dt.date(2021, 12, 1), 281.5),
        (dt.date(2026, 11, 1), 337.0),
    ]


def test_collect_drops_non_finite_values_and_future_dates(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 어댑터가 걸러 주지 못한 값이 와도 저장하지 않는다
    yahoo = FakeMacroSource("yahoo")
    received = [
        _point(dt.date(2026, 12, 21), float("nan")),
        _point(dt.date(2026, 12, 22), float("inf")),
        _point(dt.date(2026, 12, 23), 71.0),
        _point(TODAY, 72.0),
        _point(TODAY + dt.timedelta(days=1), 73.0),  # 오늘(한국 날짜)보다 뒤다
    ]
    monkeypatch.setattr(yahoo, "macro_points", lambda code, start, end: list(received))
    _register(monkeypatch, config, yahoo)
    series_id = _add_series(session, "WTI", adapter="yahoo")

    with caplog.at_level(logging.WARNING, logger="alpha_desk.collectors.macro"):
        result = macro.collect(context, NOW)

    assert result == JobResult(row_count=2, adapters=("yahoo",))
    assert _stored(session, series_id) == [(dt.date(2026, 12, 23), 71.0), (TODAY, 72.0)]
    assert "거시지표 WTI" in caplog.text and "3건을 버립니다" in caplog.text
    # 버릴 것이 없으면 경고하지 않는다
    caplog.clear()
    del received[:2], received[-1]
    with caplog.at_level(logging.WARNING, logger="alpha_desk.collectors.macro"):
        macro.collect(context, NOW)
    assert caplog.text == ""


def test_collect_monthly_series_starts_three_months_before_last(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    fred = FakeMacroSource("fred")
    months = [dt.date(2026, month, 1) for month in range(6, 12)]
    fred.points["src-US_CPI"] = [_point(day, 330.0 + day.month) for day in months]
    _register(monkeypatch, config, fred)
    series_id = _add_series(session, "US_CPI", adapter="fred", frequency=MacroFrequency.MONTHLY)
    assert macro.collect(context, NOW).row_count == 6

    # 9월 값이 수정됐다. 마지막 저장 월(11월)의 3개월 전(8월 1일)부터 다시 받는다
    fred.points["src-US_CPI"][3] = _point(dt.date(2026, 9, 1), 339.5)
    assert macro.collect(context, NOW).row_count == 4

    assert fred.calls[1] == ("src-US_CPI", dt.date(2026, 8, 1), TODAY)
    stored = dict(_stored(session, series_id))
    assert len(stored) == 6 and stored[dt.date(2026, 9, 1)] == 339.5


def test_overlap_start_of_monthly_series_crosses_the_year() -> None:
    monthly = models.MacroSeries(frequency=MacroFrequency.MONTHLY)
    daily = models.MacroSeries(frequency=MacroFrequency.DAILY)
    assert macro._overlap_start(monthly, dt.date(2027, 2, 1)) == dt.date(2026, 11, 1)
    assert macro._overlap_start(monthly, dt.date(2027, 3, 1)) == dt.date(2026, 12, 1)
    assert macro._overlap_start(monthly, dt.date(2027, 4, 1)) == dt.date(2027, 1, 1)
    assert macro._overlap_start(daily, dt.date(2027, 1, 4)) == dt.date(2026, 12, 28)


def test_collect_follows_sort_order_and_skips_inactive_series(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    ecos, yahoo = FakeMacroSource("ecos"), FakeMacroSource("yahoo")
    _register(monkeypatch, config, ecos, yahoo)
    _add_series(session, "VIX", adapter="yahoo", order=3)
    _add_series(session, "USD_KRW", order=2)
    _add_series(session, "OFF", order=1, is_active=False)
    _add_series(session, "DXY", adapter="yahoo", order=1)

    calls: list[str] = []
    for fake in (ecos, yahoo):
        monkeypatch.setattr(fake, "macro_points", lambda code, start, end: calls.append(code) or [])
    result = macro.collect(context, NOW)

    assert calls == ["src-DXY", "src-USD_KRW", "src-VIX"]
    assert result == JobResult(adapters=("yahoo", "ecos"))


def test_collect_partial_failure_continues_and_reports_failed_series(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ecos, fred = FakeMacroSource("ecos"), FakeMacroSource("fred")
    ecos.errors["src-KR_BASE_RATE"] = TemporaryError("ecos", "macro_points", "HTTP 503")
    ecos.points["src-USD_KRW"] = [_point(TODAY, 1450.0)]
    fred.errors["src-US_FED_RATE"] = FormatChangedError("fred", "macro_points", "x", "원본")
    _register(monkeypatch, config, ecos, fred)
    _add_series(session, "KR_BASE_RATE", order=1)
    _add_series(session, "US_FED_RATE", adapter="fred", order=2)
    usd_krw = _add_series(session, "USD_KRW", order=3)

    with caplog.at_level(logging.WARNING, logger="alpha_desk.collectors.macro"):
        result = macro.collect(context, NOW)

    assert result == JobResult(
        row_count=1,
        failed_targets=("KR_BASE_RATE", "US_FED_RATE"),
        adapters=("ecos", "fred"),
        error_kind=ErrorKind.FORMAT_CHANGED,  # 형식 변경을 앞세운다
        raw_response="원본",
        format_changes=(FormatChange("fred", "x"),),  # 일시 장애는 싣지 않는다
    )
    assert _stored(session, usd_krw) == [(TODAY, 1450.0)]
    assert "거시지표 KR_BASE_RATE 실패" in caplog.text


def test_collect_failed_series_is_retried_from_the_same_start(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    ecos = FakeMacroSource("ecos")
    ecos.errors["src-KR_BASE_RATE"] = AuthError("ecos", "macro_points", "INFO-100")
    _register(monkeypatch, config, ecos)
    series_id = _add_series(session, "KR_BASE_RATE")
    assert macro.collect(context, NOW).error_kind == ErrorKind.AUTH

    ecos.errors.clear()
    ecos.points["src-KR_BASE_RATE"] = [_point(dt.date(2022, 1, 3), 1.25)]
    assert macro.collect(context, NOW).row_count == 1
    assert [start for _, start, _ in ecos.calls] == [BACKFILL_START, BACKFILL_START]
    assert _stored(session, series_id) == [(dt.date(2022, 1, 3), 1.25)]


def test_collect_skips_series_of_unconfigured_adapter(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    goldapi, yahoo = FakeMacroSource("goldapi", available=False), FakeMacroSource("yahoo")
    yahoo.points["src-VIX"] = [_point(TODAY, 15.0)]
    _register(monkeypatch, config, goldapi, yahoo)
    _add_series(session, "GOLD", adapter="goldapi", order=1)
    _add_series(session, "VIX", adapter="yahoo", order=2)

    with caplog.at_level(logging.INFO, logger="alpha_desk.collectors.macro"):
        result = macro.collect(context, NOW)

    # 실패로 치지 않는다
    assert result == JobResult(row_count=1, adapters=("yahoo",))
    assert goldapi.calls == []
    assert "거시지표 GOLD 건너뜀: goldapi가 설정되지 않았습니다" in caplog.text


@pytest.mark.parametrize("adapter", ["nope", "bls"])
def test_collect_series_with_wrong_adapter_is_a_failed_target(
    adapter: str,
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
) -> None:
    # 등록되지 않은 이름과 거시지표를 주지 않는 어댑터
    _register(monkeypatch, config, FakeOther())
    _add_series(session, "KR_BASE_RATE", adapter=adapter)
    assert macro.collect(context, NOW) == JobResult(
        failed_targets=("KR_BASE_RATE",), error_kind=ErrorKind.NOT_SUPPORTED
    )


def test_collect_calls_goldapi_once_per_run(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    fakes = [FakeMacroSource(name) for name in ("ecos", "fred", "yahoo", "goldapi")]
    _register(monkeypatch, config, *fakes)
    seed(session)  # 초기 지표 10종
    session.commit()

    result = macro.collect(context, NOW)

    calls = {fake.name: [code for code, _, _ in fake.calls] for fake in fakes}
    assert calls == {
        "ecos": ["722Y001/D/0101000", "817Y002/D/010200000", "731Y001/D/0000001"],
        "fred": ["DFEDTARU", "CPIAUCSL"],
        "yahoo": ["^TNX", "DX-Y.NYB", "CL=F", "^VIX"],
        "goldapi": ["XAU"],  # 한 실행에 한 번이다(시간당 10회 한도)
    }
    assert result == JobResult(adapters=("ecos", "fred", "yahoo", "goldapi"))


def test_macro_job_records_collect_run(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    today = dt.datetime.now(dt.UTC).date()
    ecos, fred = FakeMacroSource("ecos"), FakeMacroSource("fred")
    ecos.points["src-KR_BASE_RATE"] = [_point(today - dt.timedelta(days=1), 3.25)]
    fred.errors["src-US_FED_RATE"] = TemporaryError("fred", "macro_points", "HTTP 503")
    _register(monkeypatch, config, ecos, fred)
    _add_series(session, "KR_BASE_RATE", order=1)
    _add_series(session, "US_FED_RATE", adapter="fred", order=2)

    Scheduler(context).run_job("macro")

    session.expire_all()
    run = session.scalars(select(models.CollectRun)).one()
    assert (run.job, run.status, run.row_count, run.adapter, run.error_kind) == (
        "macro",
        RunStatus.FAILED,
        1,
        "ecos, fred",
        ErrorKind.TEMPORARY,
    )
    assert run.error_message == "실패한 대상: US_FED_RATE"
