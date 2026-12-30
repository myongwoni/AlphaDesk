"""실적 발표일 수집(`collectors/events.py`). 발표일과 규칙 이벤트는 `test_events.py`가 본다."""

import datetime as dt

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from alpha_desk import models, queries, routing, settings
from alpha_desk.collectors import FormatChange, JobContext, JobResult, events
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    ErrorKind,
    Event,
    EventCategory,
    FormatChangedError,
    Region,
    TemporaryError,
)

NOW = dt.datetime(2026, 12, 26, 22, 0, tzinfo=dt.UTC)  # 한국시간 12-27 07:00
TODAY = dt.date(2026, 12, 27)
END = dt.date(2027, 3, 27)  # 90일 뒤
JAN_28, FEB_2 = dt.date(2027, 1, 28), dt.date(2027, 2, 2)

ON, OFF, OFF_BY_USER = (True, False), (False, False), (False, True)


class FakeFinnhub:
    """종목 코드별로 정해 둔 실적 발표일이나 오류를 돌려주고, 받은 호출을 적어 두는 가짜 어댑터."""

    name = "finnhub"

    def __init__(self, available: bool = True) -> None:
        self.items: dict[str, list[Event]] = {}
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple[dt.date, dt.date, list[str] | None]] = []
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        return None

    def events(self, start: dt.date, end: dt.date, symbols: list[str] | None = None) -> list[Event]:
        self.calls.append((start, end, symbols))
        found = []
        for code in symbols or []:
            if code in self.errors:
                raise self.errors[code]
            found += [item for item in self.items.get(code, []) if start <= item.date <= end]
        return found


def _earnings(code: str, quarter: int, day: dt.date, note: str | None = None) -> Event:
    """어댑터가 주는 꼴. 제목과 `source_id`에 종목 코드가 들어 있다."""
    return Event(
        source_id=f"{code}:2027:{quarter}",
        date=day,
        region=Region.US,
        category=EventCategory.EARNINGS,
        title=f"{code} 실적 발표 (FY2027 Q{quarter})",
        symbol=code,
        note=note,
    )


@pytest.fixture
def context(config: Config, engine: Engine, session: Session) -> JobContext:
    """발표일과 규칙 이벤트를 비운 실행 환경. 결과에 실적 발표일만 남는다."""
    settings.put(session, "event.releases", [])
    settings.put(session, "event.rules", [])
    session.commit()
    return JobContext(config=config, session_factory=create_session_factory(engine))


@pytest.fixture
def finnhub(monkeypatch: pytest.MonkeyPatch, config: Config) -> FakeFinnhub:
    fake = FakeFinnhub()
    _register(monkeypatch, config, fake)
    return fake


def _register(monkeypatch: pytest.MonkeyPatch, config: Config, *fakes: object) -> None:
    factories = [lambda _config, fake=fake: fake for fake in fakes]
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", factories)
    routing.register_adapters(config)


def _add_symbol(session: Session, code: str, name: str, **values: object) -> int:
    fields: dict[str, object] = {
        "market": "US",
        "kind": "stock",
        "currency": "USD",
        "is_watch": True,
    }
    row = models.Symbol(code=code, name=name, **(fields | values))
    session.add(row)
    session.commit()
    return row.id


@pytest.fixture
def aapl(session: Session) -> int:
    return _add_symbol(session, "AAPL", "Apple Inc.")


@pytest.fixture
def msft(session: Session) -> int:
    return _add_symbol(session, "MSFT", "Microsoft Corporation")


def _rows(session: Session) -> list[models.Event]:
    session.expire_all()
    return list(
        session.scalars(
            select(models.Event)
            .where(models.Event.source == "finnhub")
            .order_by(models.Event.source_id)
        )
    )


def _states(session: Session) -> dict[str, tuple[bool, bool]]:
    """`source_id` → (켜짐, 사용자가 끔)."""
    return {row.source_id: (row.is_active, row.disabled_by_user) for row in _rows(session)}


def _edit(session: Session, source_id: str, **values: object) -> None:
    """관리 화면에서 고친 것처럼(또는 지난 실행이 남긴 것처럼) 값을 바꾼다."""
    row = session.scalars(select(models.Event).where(models.Event.source_id == source_id)).one()
    for name, value in values.items():
        setattr(row, name, value)
    session.commit()


# --- 저장 ---


def test_collect_adds_earnings_of_us_watch_stocks(
    finnhub: FakeFinnhub, context: JobContext, session: Session, aapl: int, msft: int
) -> None:
    _add_symbol(session, "SPY", "SPDR S&P 500", kind="etf")
    _add_symbol(session, "005930", "삼성전자", market="KR", currency="KRW")
    _add_symbol(session, "NVDA", "NVIDIA Corporation", is_watch=False)
    _add_symbol(session, "TSLA", "Tesla, Inc.", is_active=False)
    finnhub.items = {
        "AAPL": [_earnings("AAPL", 1, JAN_28, "장 마감 뒤")],
        "MSFT": [_earnings("MSFT", 2, FEB_2)],
    }

    result = events.collect(context, NOW)

    assert result == JobResult(row_count=2, adapters=("finnhub",))
    # 켜진 미국 관심종목(주식)만 종목마다 한 번씩, 오늘부터 90일 뒤까지 부른다
    assert finnhub.calls == [(TODAY, END, ["AAPL"]), (TODAY, END, ["MSFT"])]
    first, second = _rows(session)
    assert (first.source_id, first.date, first.symbol_id) == ("AAPL:2027:1", JAN_28, aapl)
    assert (first.region, first.category, first.importance) == ("US", "earnings", "high")
    assert (first.title, first.note) == ("Apple Inc. 실적 발표 (FY2027 Q1)", "장 마감 뒤")
    assert (first.related, first.is_active, first.disabled_by_user) == (None, True, False)
    assert (second.title, second.note) == ("Microsoft Corporation 실적 발표 (FY2027 Q2)", None)
    assert second.symbol_id == msft

    assert events.collect(context, NOW).row_count == 0  # 다시 실행해도 바뀌지 않는다
    assert len(_rows(session)) == 2


def test_collect_passes_provider_code_and_stores_common_code(
    finnhub: FakeFinnhub, context: JobContext, session: Session
) -> None:
    symbol_id = _add_symbol(session, "BRK-B", "Berkshire Hathaway Inc.")
    session.add(models.SymbolCode(symbol_id=symbol_id, adapter="finnhub", code="BRK.B"))
    session.commit()
    finnhub.items = {"BRK.B": [_earnings("BRK.B", 1, FEB_2)]}

    events.collect(context, NOW)

    assert finnhub.calls == [(TODAY, END, ["BRK.B"])]
    (row,) = _rows(session)
    assert row.source_id == "BRK-B:2027:1"
    assert row.title == "Berkshire Hathaway Inc. 실적 발표 (FY2027 Q1)"


def test_collect_date_change_moves_the_same_event(
    finnhub: FakeFinnhub, context: JobContext, session: Session, aapl: int
) -> None:
    finnhub.items = {"AAPL": [_earnings("AAPL", 1, JAN_28)]}
    events.collect(context, NOW)

    finnhub.items = {"AAPL": [_earnings("AAPL", 1, FEB_2)]}
    assert events.collect(context, NOW).row_count == 1

    (row,) = _rows(session)
    assert (row.source_id, row.date, row.is_active) == ("AAPL:2027:1", FEB_2, True)


def test_collect_refreshes_its_own_note_and_keeps_the_users(
    finnhub: FakeFinnhub, context: JobContext, session: Session, aapl: int, msft: int
) -> None:
    finnhub.items = {
        "AAPL": [_earnings("AAPL", 1, JAN_28), _earnings("AAPL", 2, FEB_2, "장 시작 전")],
        "MSFT": [_earnings("MSFT", 2, FEB_2, "장중"), _earnings("MSFT", 3, FEB_2, "장중")],
    }
    events.collect(context, NOW)
    _edit(session, "MSFT:2027:2", note="콘퍼런스 콜 07:00")

    finnhub.items = {
        # 빈 메모는 채우고, 수집이 넣은 문구는 새 문구로 바꾼다
        "AAPL": [
            _earnings("AAPL", 1, JAN_28, "장 마감 뒤"),
            _earnings("AAPL", 2, FEB_2, "장 마감 뒤"),
        ],
        # 사용자가 적은 메모는 두고, 발표 시점이 빈 값으로 바뀌면 수집이 넣은 메모를 비운다
        "MSFT": [_earnings("MSFT", 2, FEB_2, "장 마감 뒤"), _earnings("MSFT", 3, FEB_2)],
    }
    assert events.collect(context, NOW).row_count == 3

    assert {row.source_id: row.note for row in _rows(session)} == {
        "AAPL:2027:1": "장 마감 뒤",
        "AAPL:2027:2": "장 마감 뒤",
        "MSFT:2027:2": "콘퍼런스 콜 07:00",
        "MSFT:2027:3": None,
    }

    # 발표 시점이 비어도 사용자가 적은 메모는 지우지 않는다
    finnhub.items["MSFT"] = [_earnings("MSFT", 2, FEB_2), _earnings("MSFT", 3, FEB_2)]
    assert events.collect(context, NOW).row_count == 0
    assert _rows(session)[2].note == "콘퍼런스 콜 07:00"


def test_collect_note_shapes_are_judged_by_source(
    finnhub: FakeFinnhub, context: JobContext, session: Session, aapl: int
) -> None:
    finnhub.items = {"AAPL": [_earnings("AAPL", 1, JAN_28), _earnings("AAPL", 2, FEB_2)]}
    events.collect(context, NOW)
    # 발표 시각 꼴은 다른 출처의 수집 메모다. 실적 발표에서는 사용자가 적은 것으로 본다
    _edit(session, "AAPL:2027:1", note="한국시간 22:30")

    finnhub.items = {
        "AAPL": [_earnings("AAPL", 1, JAN_28, "장 마감 뒤"), _earnings("AAPL", 2, FEB_2)]
    }
    assert events.collect(context, NOW).row_count == 0
    assert _rows(session)[0].note == "한국시간 22:30"


def test_collect_keeps_what_the_user_turned_off_and_edited(
    finnhub: FakeFinnhub, context: JobContext, session: Session, aapl: int
) -> None:
    finnhub.items = {"AAPL": [_earnings("AAPL", 1, JAN_28), _earnings("AAPL", 2, FEB_2)]}
    events.collect(context, NOW)
    _edit(session, "AAPL:2027:1", is_active=False, disabled_by_user=True)
    _edit(session, "AAPL:2027:2", title="애플 실적", importance="normal")

    assert events.collect(context, NOW).row_count == 0

    assert _states(session) == {"AAPL:2027:1": OFF_BY_USER, "AAPL:2027:2": ON}
    second = _rows(session)[1]
    assert (second.title, second.importance) == ("애플 실적", "normal")


# --- 끄기와 다시 켜기 ---


def test_collect_turns_off_upcoming_events_missing_from_the_list(
    finnhub: FakeFinnhub, context: JobContext, session: Session, aapl: int, msft: int
) -> None:
    finnhub.items = {
        "AAPL": [_earnings("AAPL", 1, JAN_28), _earnings("AAPL", 2, FEB_2)],
        "MSFT": [_earnings("MSFT", 2, FEB_2)],
    }
    events.collect(context, NOW)
    session.add(
        models.Event(
            source="finnhub",
            source_id="AAPL:2026:4",
            date=TODAY - dt.timedelta(days=1),  # 지난 이벤트
            region="US",
            category="earnings",
            importance="high",
            title="Apple Inc. 실적 발표 (FY2026 Q4)",
            symbol_id=aapl,
        )
    )
    session.commit()

    finnhub.items = {"AAPL": [_earnings("AAPL", 2, FEB_2)], "MSFT": []}
    assert events.collect(context, NOW).row_count == 1

    assert _states(session) == {
        "AAPL:2026:4": ON,  # 지난 이벤트는 건드리지 않는다
        "AAPL:2027:1": OFF,
        "AAPL:2027:2": ON,
        "MSFT:2027:2": ON,  # 받은 행이 없는 종목은 끄지 않는다
    }

    # 수집이 끈 것은 목록에 다시 나오면 켠다
    finnhub.items["AAPL"] = [_earnings("AAPL", 1, JAN_28), _earnings("AAPL", 2, FEB_2)]
    assert events.collect(context, NOW).row_count == 1
    assert _states(session)["AAPL:2027:1"] == ON


def test_collect_turns_off_events_of_dropped_symbols_and_on_again(
    finnhub: FakeFinnhub, context: JobContext, session: Session, aapl: int, msft: int
) -> None:
    finnhub.items = {
        "AAPL": [_earnings("AAPL", 1, JAN_28), _earnings("AAPL", 2, FEB_2)],
        "MSFT": [_earnings("MSFT", 2, FEB_2)],
    }
    events.collect(context, NOW)
    _edit(session, "AAPL:2027:2", is_active=False, disabled_by_user=True)
    session.get_one(models.Symbol, aapl).is_active = False  # 꺼진 종목
    session.get_one(models.Symbol, msft).is_watch = False  # 관심종목에서 빠진 종목
    session.commit()
    finnhub.calls.clear()

    assert events.collect(context, NOW) == JobResult(row_count=2)

    assert finnhub.calls == []  # 대상이 아닌 종목은 부르지 않는다
    assert _states(session) == {
        "AAPL:2027:1": OFF,
        "AAPL:2027:2": OFF_BY_USER,
        "MSFT:2027:2": OFF,
    }

    session.get_one(models.Symbol, aapl).is_active = True
    session.commit()
    assert events.collect(context, NOW) == JobResult(row_count=1, adapters=("finnhub",))
    assert _states(session) == {
        "AAPL:2027:1": ON,
        "AAPL:2027:2": OFF_BY_USER,  # 사용자가 끈 것은 켜지 않는다
        "MSFT:2027:2": OFF,
    }


def test_collect_overlapping_manual_event_wins(
    finnhub: FakeFinnhub, context: JobContext, session: Session, aapl: int
) -> None:
    session.add(
        models.Event(
            source="manual",
            source_id="m1",
            date=JAN_28,
            region="US",
            category="earnings",
            importance="high",
            title="Apple Inc. 실적 발표 (FY2027 Q1)",
        )
    )
    session.commit()
    finnhub.items = {"AAPL": [_earnings("AAPL", 1, JAN_28), _earnings("AAPL", 2, FEB_2)]}

    assert events.collect(context, NOW).row_count == 1
    assert _states(session) == {"AAPL:2027:2": ON}


# --- 실패와 건너뛰기 ---


def test_collect_one_symbol_failure_leaves_the_rest(
    finnhub: FakeFinnhub, context: JobContext, session: Session, aapl: int, msft: int
) -> None:
    finnhub.items = {"AAPL": [_earnings("AAPL", 1, JAN_28)]}
    events.collect(context, NOW)

    finnhub.errors = {"AAPL": FormatChangedError("finnhub", "events", "date 항목이 없습니다", "{}")}
    finnhub.items = {"MSFT": [_earnings("MSFT", 2, FEB_2)]}
    result = events.collect(context, NOW)

    assert result == JobResult(
        row_count=1,
        failed_targets=("US:AAPL",),
        adapters=("finnhub",),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response="{}",
        format_changes=(FormatChange("finnhub", "date 항목이 없습니다"),),
    )
    assert _states(session) == {"AAPL:2027:1": ON, "MSFT:2027:2": ON}

    finnhub.errors = {"MSFT": TemporaryError("finnhub", "events", "HTTP 503")}
    result = events.collect(context, NOW)
    assert (result.failed_targets, result.error_kind) == (("US:MSFT",), ErrorKind.TEMPORARY)


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (AuthError("finnhub", "events", "HTTP 401 Invalid API key"), ErrorKind.AUTH),
        (
            TemporaryError("finnhub", "events", "3회 재시도 후 실패: HTTP 429"),
            ErrorKind.TEMPORARY,
        ),
    ],
)
def test_collect_auth_or_rate_limit_skips_the_remaining_symbols(
    finnhub: FakeFinnhub,
    context: JobContext,
    session: Session,
    aapl: int,
    msft: int,
    error: AdapterError,
    kind: ErrorKind,
) -> None:
    _add_symbol(session, "NVDA", "NVIDIA Corp")
    finnhub.errors = {"AAPL": error}
    finnhub.items = {"MSFT": [_earnings("MSFT", 2, FEB_2)]}

    result = events.collect(context, NOW)

    # 더 불러도 같은 오류다. 남은 종목은 부르지 않고 실패 대상으로만 남긴다
    assert [symbols for _, _, symbols in finnhub.calls] == [["AAPL"]]
    assert result == JobResult(
        failed_targets=("US:AAPL", "US:MSFT", "US:NVDA"),
        adapters=("finnhub",),
        error_kind=kind,
    )
    assert _rows(session) == []


@pytest.mark.parametrize("fakes", [(), (FakeFinnhub(available=False),)])
def test_collect_skips_earnings_without_finnhub(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    aapl: int,
    fakes: tuple[FakeFinnhub, ...],
) -> None:
    _register(monkeypatch, config, *fakes)

    # 등록되지 않았거나 키가 없으면 실패로 치지 않고 건너뛴다
    assert events.collect(context, NOW) == JobResult()
    assert _rows(session) == [] and all(fake.calls == [] for fake in fakes)


# --- 보여 주는 곳 ---


def test_earnings_are_not_on_the_macro_screen_but_are_the_next_earnings(
    finnhub: FakeFinnhub, context: JobContext, session: Session, aapl: int
) -> None:
    finnhub.items = {"AAPL": [_earnings("AAPL", 1, JAN_28), _earnings("AAPL", 2, FEB_2)]}
    events.collect(context, NOW)

    assert queries.events_between(session, TODAY, END) == []
    assert len(queries.events_between(session, TODAY, END, shown_only=False)) == 2
    assert queries.next_earnings(session, [aapl], TODAY)[aapl].source_id == "AAPL:2027:1"
