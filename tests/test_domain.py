import dataclasses

import pytest

from alpha_desk import domain
from alpha_desk.domain import AdapterError, ErrorKind

# 어댑터 명세 2절의 표
SPEC_FIELDS: dict[str, list[str]] = {
    "DailyBar": ["date", "open", "high", "low", "close", "volume", "trade_value"],
    "InvestorFlow": ["date", "foreign_net", "institution_net", "individual_net"],
    "SectorGroupRef": ["code", "name"],
    "SectorSnapshot": ["code", "change_pct", "return_pct", "members"],
    "SectorMember": ["code", "name", "change_pct", "return_pct", "trade_value"],
    "Disclosure": ["source_id", "title", "form_type", "filed_at", "url"],
    "FinancialItem": [
        "fiscal_year",
        "fiscal_period",
        "period_end",
        "account",
        "value",
        "currency",
    ],
    "Company": ["name", "identifier"],
    "NewsItem": ["title", "url", "publisher", "published_at", "snippet"],
    "MacroPoint": ["date", "value"],
    "Event": ["source_id", "date", "region", "category", "title", "symbol", "note"],
    "Message": ["title", "sections", "url"],
    "MessageSection": ["heading", "lines", "is_table"],
}

SPEC_ERRORS: dict[str, ErrorKind] = {
    "TemporaryError": ErrorKind.TEMPORARY,
    "AuthError": ErrorKind.AUTH,
    "FormatChangedError": ErrorKind.FORMAT_CHANGED,
    "NotSupportedError": ErrorKind.NOT_SUPPORTED,
}


@pytest.mark.parametrize("name", SPEC_FIELDS)
def test_format_fields_match_spec(name: str) -> None:
    fields = [field.name for field in dataclasses.fields(getattr(domain, name))]
    assert fields == SPEC_FIELDS[name]


def test_format_is_immutable() -> None:
    point = domain.MacroPoint(date=domain.dt.date(2026, 1, 2), value=1.5)
    with pytest.raises(dataclasses.FrozenInstanceError):
        point.value = 2.0  # type: ignore[misc]


def test_optional_field_defaults_to_none() -> None:
    section = domain.MessageSection(lines=("a",), is_table=False)
    assert section.heading is None
    event = domain.Event(
        source_id="cpi:2027-01-13",
        date=domain.dt.date(2027, 1, 13),
        region=domain.Region.US,
        category=domain.EventCategory.DATA,
        title="미국 소비자물가",
    )
    assert event.symbol is None and event.note is None


def test_m4_values_match_spec() -> None:
    # DB에 문자열로 저장하는 값이다(DB 명세 3.4절·3.5절)
    assert (domain.DataKind.MACRO, domain.DataKind.EVENTS) == ("macro", "events")
    assert [str(value) for value in domain.Importance] == ["high", "normal"]
    assert [str(value) for value in domain.MacroFrequency] == ["D", "M"]
    assert [str(value) for value in domain.MacroDisplay] == ["value", "yoy"]


def test_alert_kind_matches_spec() -> None:
    # 발송 기록에 문자열로 저장하는 값이다(DB 명세 3.6절)
    assert [str(value) for value in domain.AlertKind] == [
        "disclosure",
        "move",
        "briefing",
        "format_changed",
    ]


def test_m6_values_match_spec() -> None:
    # 연결 설정의 키(`route.news`)와 `news_summary.sentiment`에 쓰는 값이다(DB 명세 3.3절)
    assert domain.DataKind.NEWS == "news"
    assert [str(value) for value in domain.Sentiment] == ["positive", "negative", "neutral"]


def test_m7_values_match_spec() -> None:
    # 연결 설정의 키(`route.sectors`)와 `leading_sector_daily.status`에 쓰는 값이다(DB 명세 3.2절)
    assert domain.DataKind.SECTORS == "sectors"
    assert [str(value) for value in domain.LeadingStatus] == ["new", "keep", "exit"]


def test_sector_snapshot_members_default_to_empty() -> None:
    # 구성 종목을 요청하지 않은 조회는 `members`가 비어 있다. 날짜는 없다(수집기가 정한다)
    snapshot = domain.SectorSnapshot(code="141", change_pct=-0.5, return_pct=12.3)
    assert snapshot.members == ()
    member = domain.SectorMember(code="0015G0", name="그린광학", change_pct=1.0, return_pct=-2.0)
    assert member.trade_value is None
    full = domain.SectorSnapshot(code="141", change_pct=-0.5, return_pct=12.3, members=(member,))
    assert full.members == (member,)


@pytest.mark.parametrize("name", SPEC_ERRORS)
def test_error_carries_four_items(name: str) -> None:
    error = getattr(domain, name)("kiwoom", "daily_bars", "시간 초과", '{"rc": 1}')
    assert isinstance(error, AdapterError)
    assert (error.adapter, error.operation, error.cause, error.raw_response) == (
        "kiwoom",
        "daily_bars",
        "시간 초과",
        '{"rc": 1}',
    )
    assert error.kind is SPEC_ERRORS[name]
    assert "kiwoom" in str(error) and "시간 초과" in str(error)
