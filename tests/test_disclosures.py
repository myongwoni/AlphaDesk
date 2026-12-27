import datetime as dt
import logging

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from alpha_desk import domain, models, routing, settings
from alpha_desk.collectors import (
    FormatChange,
    JobContext,
    JobResult,
    disclosures,
    ensure_identifier,
)
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    AuthError,
    Company,
    ErrorKind,
    FormatChangedError,
    Market,
    RunStatus,
    SymbolKind,
    TemporaryError,
)
from alpha_desk.scheduler import KST, Scheduler

NOW = dt.datetime(2026, 12, 24, 1, 30, tzinfo=dt.UTC)  # 한국시간 12-24 10:30
# 초기값인 365일 전의 0시(한국 시각)
BACKFILL_SINCE = dt.datetime(2025, 12, 24, tzinfo=KST)
OWNERSHIP_TITLE = "임원ㆍ주요주주특정증권등소유상황보고서"


class FakeDisclosureSource:
    """식별자별로 정해 둔 공시나 오류를 돌려주고, 받은 호출을 적어 두는 가짜 어댑터.

    실제 어댑터처럼 `inclusive_day`가 참이면 기준 시각의 한국 날짜부터(dart), 거짓이면
    기준 시각부터(edgar) 돌려준다.
    """

    def __init__(
        self,
        name: str,
        items: dict[str, list[domain.Disclosure]],
        companies: dict[str, Company] | None = None,
        inclusive_day: bool = False,
        available: bool = True,
    ) -> None:
        self.name = name
        self.items = items
        self.companies = companies or {}
        self.errors: dict[str, Exception] = {}
        self.company_errors: dict[str, Exception] = {}
        self.calls: list[tuple[str, dt.datetime]] = []
        self.company_calls: list[tuple[Market, str]] = []
        self._inclusive_day = inclusive_day
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        return None

    def company(self, market: Market, code: str) -> Company | None:
        self.company_calls.append((market, code))
        if code in self.company_errors:
            raise self.company_errors[code]
        return self.companies.get(code)

    def disclosures(self, corp_id: str, since: dt.datetime) -> list[domain.Disclosure]:
        self.calls.append((corp_id, since))
        if corp_id in self.errors:
            raise self.errors[corp_id]
        if self._inclusive_day:
            day = since.astimezone(KST).date()
            since = dt.datetime.combine(day, dt.time(), tzinfo=KST)
        found = [item for item in self.items.get(corp_id, []) if item.filed_at >= since]
        return sorted(found, key=lambda item: (item.filed_at, item.source_id))


def _kr(source_id: str, day: dt.date, title: str = "주요사항보고서") -> domain.Disclosure:
    """국내 공시. 접수 시각은 접수일 0시(한국 시각)이고 서식이 없다."""
    return domain.Disclosure(
        source_id=source_id,
        title=title,
        filed_at=dt.datetime.combine(day, dt.time(), tzinfo=KST),
        url=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={source_id}",
    )


def _us(source_id: str, filed_at: dt.datetime, form_type: str = "8-K") -> domain.Disclosure:
    return domain.Disclosure(
        source_id=source_id,
        title=form_type,
        form_type=form_type,
        filed_at=filed_at,
        url=f"https://www.sec.gov/Archives/{source_id}.htm",
    )


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config=config, session_factory=create_session_factory(engine))


def _register(
    monkeypatch: pytest.MonkeyPatch, config: Config, *fakes: FakeDisclosureSource
) -> None:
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


def _stored(session: Session, symbol_id: int) -> list[models.Disclosure]:
    session.expire_all()
    return list(
        session.scalars(
            select(models.Disclosure)
            .where(models.Disclosure.symbol_id == symbol_id)
            .order_by(models.Disclosure.filed_at, models.Disclosure.source_id)
        )
    )


def test_collect_first_load_requests_backfill_days_and_stores_all(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    items = [
        _kr("20261201000001", dt.date(2026, 12, 1)),
        _kr("20261223000002", dt.date(2026, 12, 23)),
    ]
    dart = FakeDisclosureSource("dart", {"00126380": items}, inclusive_day=True)
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")

    result = disclosures.collect(context, Market.KR, NOW)

    assert result == JobResult(row_count=2, adapters=("dart",))
    assert dart.calls == [("00126380", BACKFILL_SINCE)]
    assert dart.calls[0][1].tzinfo is not None
    assert dart.company_calls == []  # 식별자가 있으면 찾지 않는다
    first, last = _stored(session, symbol_id)
    assert (first.source, first.source_id, first.title, first.form_type, first.url) == (
        "dart",
        "20261201000001",
        "주요사항보고서",
        None,
        "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261201000001",
    )
    # 접수일 0시(한국 시각)를 UTC로 저장한다
    assert last.filed_at == dt.datetime(2026, 12, 22, 15, 0, tzinfo=dt.UTC)


def test_collect_backfill_days_follows_setting(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeDisclosureSource("dart", {}, inclusive_day=True)
    _register(monkeypatch, config, dart)
    _add_symbol(session, "005930", dart_corp_code="00126380")
    settings.put(session, "backfill.disclosure_days", 30)
    session.commit()

    assert disclosures.collect(context, Market.KR, NOW) == JobResult(adapters=("dart",))
    assert dart.calls == [("00126380", dt.datetime(2026, 11, 24, tzinfo=KST))]


def test_collect_incremental_starts_at_last_filed_at_and_skips_stored(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    day = dt.date(2026, 12, 23)
    items = [_kr("20261201000001", dt.date(2026, 12, 1)), _kr("20261223000002", day)]
    dart = FakeDisclosureSource("dart", {"00126380": items}, inclusive_day=True)
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")
    assert disclosures.collect(context, Market.KR, NOW).row_count == 2

    # 같은 날 접수된 공시가 하나 더 생겼다. 마지막 접수일부터 다시 받아 없는 것만 넣는다
    items.append(_kr("20261223000003", day))
    result = disclosures.collect(context, Market.KR, NOW)

    assert result == JobResult(row_count=1, adapters=("dart",))
    assert dart.calls[1] == ("00126380", dt.datetime.combine(day, dt.time(), tzinfo=KST))
    assert [row.source_id for row in _stored(session, symbol_id)] == [
        "20261201000001",
        "20261223000002",
        "20261223000003",
    ]
    # 한 번 더 실행해도 건수가 늘지 않는다
    assert disclosures.collect(context, Market.KR, NOW) == JobResult(adapters=("dart",))
    assert len(_stored(session, symbol_id)) == 3


def test_collect_skips_duplicates_in_response_and_stores_per_symbol(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    filed_at = dt.datetime(2026, 12, 20, 21, 5, tzinfo=dt.UTC)
    shared = _us("0001652044-26-000001", filed_at)

    class Repeating(FakeDisclosureSource):
        def disclosures(self, corp_id: str, since: dt.datetime) -> list[domain.Disclosure]:
            return super().disclosures(corp_id, since) * 2  # 같은 건을 두 번 준다

    # 한 회사의 두 종목은 식별자가 같아 같은 공시를 받는다
    edgar = Repeating("edgar", {"0001652044": [shared]})
    _register(monkeypatch, config, edgar)
    first_id = _add_symbol(session, "GOOGL", Market.US, sec_cik="0001652044")
    second_id = _add_symbol(session, "GOOG", Market.US, sec_cik="0001652044")

    result = disclosures.collect(context, Market.US, NOW)

    # 한 응답 안의 중복은 한 번만 넣고, 다른 종목에 저장된 접수번호는 이 종목에도 넣는다
    assert result == JobResult(row_count=2, adapters=("edgar",))
    assert [call[0] for call in edgar.calls] == ["0001652044"] * 2
    for symbol_id in (first_id, second_id):
        assert [row.source_id for row in _stored(session, symbol_id)] == ["0001652044-26-000001"]
    # 다시 실행해도 늘지 않는다
    assert disclosures.collect(context, Market.US, NOW) == JobResult(adapters=("edgar",))
    assert len(_stored(session, first_id)) == 1 and len(_stored(session, second_id)) == 1


def test_collect_excludes_kr_titles_containing_rule(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    day = dt.date(2026, 12, 10)
    items = [
        _kr("1", day, OWNERSHIP_TITLE),
        _kr("2", day, f"[기재정정]{OWNERSHIP_TITLE}"),
        _kr("3", day, "주식등의대량보유상황보고서(일반)"),
        _kr("4", day, "분기보고서 (2026.09)"),
    ]
    dart = FakeDisclosureSource("dart", {"00126380": items}, inclusive_day=True)
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")

    result = disclosures.collect(context, Market.KR, NOW)

    assert result == JobResult(row_count=2, adapters=("dart",))  # 제외한 건은 세지 않는다
    assert [row.source_id for row in _stored(session, symbol_id)] == ["3", "4"]


US_FILED_AT = dt.datetime(2026, 12, 10, 21, 0, tzinfo=dt.UTC)


def _us_forms(*forms: str | None) -> list[domain.Disclosure]:
    """서식만 다른 미국 공시. 서식이 `None`이면 서식 없는 공시다."""
    return [
        domain.Disclosure(
            source_id=f"id-{index:02d}",
            title=form or "서식 없음",
            form_type=form,
            filed_at=US_FILED_AT,
            url=f"https://www.sec.gov/Archives/id-{index:02d}.htm",
        )
        for index, form in enumerate(forms)
    ]


def test_collect_us_stores_only_included_forms_and_their_amendments(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    # JPM은 1년 공시의 99%가 구조화 채권 발행 서류(`424B2`, `FWP`)였다
    items = _us_forms(
        "424B2",
        "FWP",
        "13F-HR",
        "4",
        "8-K",
        "8-K/A",
        "10-Q",
        "SCHEDULE 13G/A",
        "DEF 14A",
        "DEFA14A",  # `DEF 14A`와 앞부분만 비슷한 다른 서식
        "SC 13G",
        None,  # 서식이 없으면 받을 서식인지 알 수 없다
    )
    edgar = FakeDisclosureSource("edgar", {"0000019617": items})
    _register(monkeypatch, config, edgar)
    symbol_id = _add_symbol(session, "JPM", Market.US, sec_cik="0000019617")

    result = disclosures.collect(context, Market.US, NOW)

    assert result == JobResult(row_count=6, adapters=("edgar",))  # 받지 않은 건은 세지 않는다
    assert [row.form_type for row in _stored(session, symbol_id)] == [
        "8-K",
        "8-K/A",
        "10-Q",
        "SCHEDULE 13G/A",
        "DEF 14A",
        "SC 13G",
    ]


def test_collect_kr_is_not_affected_by_include(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    # 받을 서식 목록이 없는 어댑터는 모두 받는다. 국내 공시에는 서식이 없다
    assert "dart" not in settings.get(session, "disclosure.include")
    day = dt.date(2026, 12, 10)
    items = [_kr("1", day, "주요사항보고서"), _kr("2", day, "8-K")]
    dart = FakeDisclosureSource("dart", {"00126380": items}, inclusive_day=True)
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")

    assert disclosures.collect(context, Market.KR, NOW).row_count == 2
    assert [row.form_type for row in _stored(session, symbol_id)] == [None, None]


def test_collect_include_follows_setting(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    edgar = FakeDisclosureSource("edgar", {"0000320193": _us_forms("4", "8-K", "424B2", "4/A")})
    _register(monkeypatch, config, edgar)
    symbol_id = _add_symbol(session, "AAPL", Market.US, sec_cik="0000320193")
    settings.put(session, "disclosure.include", {"dart": ["8-K"], "edgar": ["4"]})  # 키는 어댑터
    session.commit()

    assert disclosures.collect(context, Market.US, NOW).row_count == 2
    assert [row.form_type for row in _stored(session, symbol_id)] == ["4", "4/A"]

    # 그 어댑터의 목록을 없애면 모두 받는다
    settings.put(session, "disclosure.include", {})
    session.commit()
    assert disclosures.collect(context, Market.US, NOW).row_count == 2
    assert [row.form_type for row in _stored(session, symbol_id)] == ["4", "8-K", "424B2", "4/A"]


def test_collect_empty_include_list_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    edgar = FakeDisclosureSource("edgar", {"0000320193": _us_forms("8-K")})
    _register(monkeypatch, config, edgar)
    symbol_id = _add_symbol(session, "AAPL", Market.US, sec_cik="0000320193")
    settings.put(session, "disclosure.include", {"edgar": []})  # 빈 목록은 "없음"과 다르다
    session.commit()

    assert disclosures.collect(context, Market.US, NOW) == JobResult(adapters=("edgar",))
    assert _stored(session, symbol_id) == []


def test_collect_applies_both_include_and_old_exclude_setting(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    # 이전 버전에서 만든 DB에는 `edgar` 목록이 든 옛 제외 규칙이 남아 있다
    old = {"dart": [OWNERSHIP_TITLE], "edgar": ["3", "4", "5", "144"]}
    settings.put(session, "disclosure.exclude", old)
    session.commit()
    items = _us_forms("4", "4/A", "144", "424B2", "8-K", "S-3", "10-Q")
    edgar = FakeDisclosureSource("edgar", {"0000320193": items})
    _register(monkeypatch, config, edgar)
    symbol_id = _add_symbol(session, "AAPL", Market.US, sec_cik="0000320193")

    assert disclosures.collect(context, Market.US, NOW).row_count == 3
    # 미국의 제외 규칙은 서식 전체로 본다. `3`이 `S-3`을 거르지 않는다
    assert [row.form_type for row in _stored(session, symbol_id)] == ["8-K", "S-3", "10-Q"]


def test_collect_exclude_rules_follow_setting(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    edgar = FakeDisclosureSource("edgar", {"0000320193": _us_forms("10-Q", "8-K", "8-K/A")})
    _register(monkeypatch, config, edgar)
    symbol_id = _add_symbol(session, "AAPL", Market.US, sec_cik="0000320193")
    # 키는 어댑터다. 받을 서식에 들었어도 제외 규칙에 걸리면 저장하지 않는다(정정본 포함)
    settings.put(session, "disclosure.exclude", {"dart": ["10-Q"], "edgar": ["8-K"]})
    session.commit()

    assert disclosures.collect(context, Market.US, NOW).row_count == 1
    assert [row.form_type for row in _stored(session, symbol_id)] == ["10-Q"]


def test_collect_us_incremental_uses_last_filed_at(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    first = dt.datetime(2026, 12, 20, 21, 5, 30, tzinfo=dt.UTC)
    items = [_us("0000320193-26-000001", first, "10-K")]
    edgar = FakeDisclosureSource("edgar", {"0000320193": items})
    _register(monkeypatch, config, edgar)
    symbol_id = _add_symbol(session, "AAPL", Market.US, sec_cik="0000320193")
    disclosures.collect(context, Market.US, NOW)

    items.append(_us("0000320193-26-000002", first + dt.timedelta(hours=1)))
    result = disclosures.collect(context, Market.US, NOW)

    assert result == JobResult(row_count=1, adapters=("edgar",))
    assert [since for _, since in edgar.calls] == [BACKFILL_SINCE, first]
    assert [row.form_type for row in _stored(session, symbol_id)] == ["10-K", "8-K"]


def test_collect_fills_missing_identifier_and_keeps_name(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    items = [_kr("1", dt.date(2026, 12, 10))]
    dart = FakeDisclosureSource(
        "dart",
        {"00126380": items},
        companies={"005930": Company(name="삼성전자", identifier="00126380")},
        inclusive_day=True,
    )
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930", name="내가 붙인 이름")

    assert disclosures.collect(context, Market.KR, NOW).row_count == 1
    assert disclosures.collect(context, Market.KR, NOW).row_count == 0

    assert dart.company_calls == [(Market.KR, "005930")]  # 저장한 뒤에는 다시 찾지 않는다
    session.expire_all()
    symbol = session.get_one(models.Symbol, symbol_id)
    assert (symbol.dart_corp_code, symbol.sec_cik, symbol.name) == (
        "00126380",
        None,
        "내가 붙인 이름",
    )


def test_collect_us_fills_sec_cik(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    edgar = FakeDisclosureSource(
        "edgar", {}, companies={"AAPL": Company(name="Apple Inc.", identifier="0000320193")}
    )
    _register(monkeypatch, config, edgar)
    symbol_id = _add_symbol(session, "AAPL", Market.US)

    assert disclosures.collect(context, Market.US, NOW) == JobResult(adapters=("edgar",))
    session.expire_all()
    symbol = session.get_one(models.Symbol, symbol_id)
    assert (symbol.sec_cik, symbol.dart_corp_code) == ("0000320193", None)
    assert edgar.calls == [("0000320193", BACKFILL_SINCE)]


def test_collect_keeps_found_identifier_when_disclosures_fail(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeDisclosureSource(
        "dart", {}, companies={"005930": Company(name="삼성전자", identifier="00126380")}
    )
    dart.errors["00126380"] = TemporaryError("dart", "disclosures", "시간 초과")
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930")

    result = disclosures.collect(context, Market.KR, NOW)

    assert result.failed_targets == ("KR:005930",)
    session.expire_all()
    assert session.get_one(models.Symbol, symbol_id).dart_corp_code == "00126380"


def test_collect_skips_symbol_without_identifier_and_logs(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    dart = FakeDisclosureSource("dart", {"00126380": [_kr("1", dt.date(2026, 12, 10))]})
    _register(monkeypatch, config, dart)
    unknown_id = _add_symbol(session, "999999")
    known_id = _add_symbol(session, "005930", dart_corp_code="00126380")

    with caplog.at_level(logging.INFO, logger="alpha_desk.collectors.disclosures"):
        result = disclosures.collect(context, Market.KR, NOW)

    assert result == JobResult(row_count=1, adapters=("dart",))  # 실패로 치지 않는다
    assert "공시 KR:999999 건너뜀: 기업 식별자를 찾지 못했습니다" in caplog.text
    assert dart.calls == [("00126380", BACKFILL_SINCE)]
    assert _stored(session, unknown_id) == [] and len(_stored(session, known_id)) == 1
    session.expire_all()
    assert session.get_one(models.Symbol, unknown_id).dart_corp_code is None


def test_collect_company_error_fails_that_symbol_only(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeDisclosureSource("dart", {"00126380": [_kr("1", dt.date(2026, 12, 10))]})
    dart.company_errors["000660"] = TemporaryError("dart", "company", "시간 초과")
    _register(monkeypatch, config, dart)
    _add_symbol(session, "000660")
    known_id = _add_symbol(session, "005930", dart_corp_code="00126380")

    result = disclosures.collect(context, Market.KR, NOW)

    assert result == JobResult(
        row_count=1,
        failed_targets=("KR:000660",),
        adapters=("dart",),
        error_kind=ErrorKind.TEMPORARY,
    )
    assert len(_stored(session, known_id)) == 1


def test_collect_one_symbol_failure_keeps_the_rest(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    day = dt.date(2026, 12, 10)
    dart = FakeDisclosureSource(
        "dart", {"00000001": [_kr("1", day)], "00000003": [_kr("3", day)]}, inclusive_day=True
    )
    dart.errors["00000002"] = AuthError("dart", "disclosures", "등록되지 않은 키입니다")
    _register(monkeypatch, config, dart)
    first_id = _add_symbol(session, "000010", dart_corp_code="00000001")
    failed_id = _add_symbol(session, "000020", dart_corp_code="00000002")
    last_id = _add_symbol(session, "000030", dart_corp_code="00000003")

    result = disclosures.collect(context, Market.KR, NOW)

    assert result == JobResult(
        row_count=2,
        failed_targets=("KR:000020",),
        adapters=("dart",),
        error_kind=ErrorKind.AUTH,
    )
    assert len(_stored(session, first_id)) == 1 and len(_stored(session, last_id)) == 1
    assert _stored(session, failed_id) == []


def test_collect_format_changed_keeps_raw_response(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeDisclosureSource("dart", {})
    dart.errors["00126380"] = FormatChangedError(
        "dart", "disclosures", "rcept_no 없음", raw_response='{"list": [{}]}'
    )
    _register(monkeypatch, config, dart)
    _add_symbol(session, "005930", dart_corp_code="00126380")

    result = disclosures.collect(context, Market.KR, NOW)

    assert (result.error_kind, result.raw_response) == (
        ErrorKind.FORMAT_CHANGED,
        '{"list": [{}]}',
    )
    assert result.failed_targets == ("KR:005930",)
    assert result.format_changes == (FormatChange("dart", "rcept_no 없음"),)


def test_collect_switch_on_format_changed_keeps_the_trace(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeDisclosureSource("dart", {})
    dart.errors["00126380"] = FormatChangedError(
        "dart", "disclosures", "rcept_no 없음", raw_response="원본"
    )
    other = FakeDisclosureSource("other", {"00126380": [_kr("1", dt.date(2026, 12, 10))]})
    _register(monkeypatch, config, dart, other)
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")
    settings.put(session, "route.disclosures", {"KR": ["dart", "other"]})
    session.commit()

    result = disclosures.collect(context, Market.KR, NOW)

    # 뒤 어댑터가 성공해 실패 대상은 없지만 형식 변경은 남는다
    assert result == JobResult(
        row_count=1,
        adapters=("dart", "other"),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response="원본",
        format_changes=(FormatChange("dart", "rcept_no 없음"),),
    )
    assert len(_stored(session, symbol_id)) == 1


def test_collect_targets_active_watch_stocks_of_the_market(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeDisclosureSource("dart", {})
    edgar = FakeDisclosureSource("edgar", {})
    _register(monkeypatch, config, dart, edgar)
    _add_symbol(session, "005930", dart_corp_code="1")
    _add_symbol(session, "069500", kind=SymbolKind.ETF, dart_corp_code="2")
    _add_symbol(session, "KOSPI", kind=SymbolKind.INDEX, dart_corp_code="3")
    _add_symbol(session, "000660", is_active=False, dart_corp_code="4")
    _add_symbol(session, "035420", is_watch=False, dart_corp_code="5")
    _add_symbol(session, "AAPL", Market.US, sec_cik="6")

    disclosures.collect(context, Market.KR, NOW)

    assert [corp_id for corp_id, _ in dart.calls] == ["1"]
    assert edgar.calls == []


def test_collect_without_available_adapter_is_skipped(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeDisclosureSource("dart", {}, available=False)
    _register(monkeypatch, config, dart)
    _add_symbol(session, "005930")

    assert disclosures.collect(context, Market.KR, NOW) == JobResult()  # 실패가 아니다
    assert dart.calls == [] and dart.company_calls == []


def test_ensure_identifier_returns_stored_value_without_lookup(session: Session) -> None:
    dart = FakeDisclosureSource("dart", {})
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")
    symbol = session.get_one(models.Symbol, symbol_id)
    assert ensure_identifier(session, symbol, [dart]) == "00126380"
    assert dart.company_calls == []


def test_ensure_identifier_keeps_value_saved_during_lookup(
    session: Session, engine: Engine
) -> None:
    symbol_id = _add_symbol(session, "005930")

    class SlowSource(FakeDisclosureSource):
        """기업 조회가 도는 사이에 관리 화면에서 식별자를 직접 저장한 상황을 만든다."""

        def company(self, market: Market, code: str) -> Company | None:
            with create_session_factory(engine)() as other:
                other.get_one(models.Symbol, symbol_id).dart_corp_code = "99999999"
                other.commit()
            return super().company(market, code)

    dart = SlowSource("dart", {}, {"005930": Company(name="삼성전자", identifier="00126380")})
    symbol = session.get_one(models.Symbol, symbol_id)
    assert ensure_identifier(session, symbol, [dart]) == "99999999"
    session.commit()
    session.expire_all()
    assert session.get_one(models.Symbol, symbol_id).dart_corp_code == "99999999"


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ({"dart": "임원"}, "dart 값은 목록"),  # 문자열 값: 글자 하나하나가 규칙이 된다
        ({"dart": ["임원", ""]}, "빈 값이 아닌 문자열"),  # 빈 문자열: 모든 제목이 걸린다
        ({"dart": [3]}, "빈 값이 아닌 문자열"),
        (["임원"], "어댑터 이름별 목록"),
        (None, "어댑터 이름별 목록"),
    ],
)
@pytest.mark.parametrize("key", ["disclosure.exclude", "disclosure.include"])
def test_collect_malformed_rule_setting_fails_without_storing(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    key: str,
    value: object,
    reason: str,
) -> None:
    dart = FakeDisclosureSource("dart", {"00126380": [_kr("1", dt.date(2026, 12, 23))]})
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")
    settings.put(session, key, value)
    session.commit()

    with pytest.raises(ValueError, match=reason):
        disclosures.collect(context, Market.KR, NOW)
    assert dart.calls == [] and _stored(session, symbol_id) == []

    # 작업 실행 틀은 원인을 수집 이력에 남긴다
    Scheduler(context).run_job("disclosures_kr")
    session.expire_all()
    run = session.scalars(select(models.CollectRun)).one()
    assert (run.status, run.error_kind) == (RunStatus.FAILED, ErrorKind.UNEXPECTED)
    assert key in run.error_message


def test_collect_stale_last_filed_at_starts_at_backfill_since(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    dart = FakeDisclosureSource("dart", {})
    _register(monkeypatch, config, dart)
    symbol_id = _add_symbol(session, "005930", dart_corp_code="00126380")
    # 오래 꺼 두었던 종목: 마지막 공시가 처음 적재 기준보다 오래됐다
    session.add(
        models.Disclosure(
            symbol_id=symbol_id,
            source="dart",
            source_id="old",
            title="주요사항보고서",
            filed_at=dt.datetime(2024, 1, 2, tzinfo=KST),
            url="https://example.com/old",
        )
    )
    session.commit()

    assert disclosures.collect(context, Market.KR, NOW) == JobResult(adapters=("dart",))
    assert dart.calls == [("00126380", BACKFILL_SINCE)]


def test_disclosure_jobs_record_collect_runs(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    today = dt.datetime.now(dt.UTC)
    dart = FakeDisclosureSource("dart", {"1": [_kr("1", today.astimezone(KST).date())]})
    edgar = FakeDisclosureSource("edgar", {})
    edgar.errors["2"] = TemporaryError("edgar", "disclosures", "HTTP 429")
    _register(monkeypatch, config, dart, edgar)
    _add_symbol(session, "005930", dart_corp_code="1")
    _add_symbol(session, "AAPL", Market.US, sec_cik="2")
    scheduler = Scheduler(context)

    scheduler.run_job("disclosures_kr")
    scheduler.run_job("disclosures_us")

    session.expire_all()
    kr, us = session.scalars(select(models.CollectRun).order_by(models.CollectRun.id))
    assert (kr.job, kr.status, kr.row_count, kr.adapter) == (
        "disclosures_kr",
        RunStatus.SUCCESS,
        1,
        "dart",
    )
    assert (us.job, us.status, us.row_count, us.adapter, us.error_kind) == (
        "disclosures_us",
        RunStatus.FAILED,
        0,
        "edgar",
        ErrorKind.TEMPORARY,
    )
    assert us.error_message == "실패한 대상: US:AAPL"
