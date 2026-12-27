import datetime as dt
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from alpha_desk.adapters import edgar
from alpha_desk.adapters.edgar import EdgarAdapter
from alpha_desk.adapters.http import MASK, RETRY_DELAYS
from alpha_desk.config import Config
from alpha_desk.domain import (
    Account,
    AdapterError,
    AuthError,
    Company,
    Disclosure,
    FinancialItem,
    FiscalPeriod,
    FormatChangedError,
    Market,
    NotSupportedError,
    TemporaryError,
)
from tests import adapter_contract as contract

FIXTURES = Path(__file__).parent / "fixtures" / "edgar"
CONTACT = "Tester contact-for-test@example.com"
NOW = dt.datetime(2026, 12, 26, 3, 0, tzinfo=dt.UTC)
SINCE = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
LONG_AGO = dt.datetime(1990, 1, 1, tzinfo=dt.UTC)
AAPL = "0000320193"
NVDA = "0001045810"
JPM = "0000019617"
TSM = "0001046179"  # 외국 기업(20-F). `ifrs-full`만 있다
SPY = "0000884394"  # ETF. 공시는 있고 재무는 404다
Q1, Q2, Q3, Q4, FY = (
    FiscalPeriod.Q1,
    FiscalPeriod.Q2,
    FiscalPeriod.Q3,
    FiscalPeriod.Q4,
    FiscalPeriod.FY,
)
REVENUE_NOW = "RevenueFromContractWithCustomerExcludingAssessedTax"

Respond = Callable[[httpx.Request], httpx.Response | None]


def _fixture_path(request: httpx.Request) -> Path:
    """요청에 맞는 표본 파일."""
    path = request.url.path
    if path == "/files/company_tickers.json":
        return FIXTURES / "company_tickers.json"
    kind = "companyfacts" if path.startswith("/api/xbrl/companyfacts/") else "submissions"
    return FIXTURES / f"{kind}_{path.rsplit('CIK', 1)[-1]}"


def _not_found() -> httpx.Response:
    return httpx.Response(404, content=(FIXTURES / "not_found.xml").read_bytes())


class FakeEdgar:
    """가짜 SEC. `respond`가 응답을 주지 않으면 표본을, 표본도 없으면 404를 준다."""

    def __init__(self, respond: Respond | None = None, tmp_path: Path | None = None) -> None:
        self.respond = respond
        self.cache_path = (tmp_path or Path("unused")) / "cache" / "edgar_tickers.json"
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.now = NOW

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET"
        # 기업 목록만 `www.sec.gov`에서 받는다
        is_tickers = request.url.path == "/files/company_tickers.json"
        assert request.url.host == ("www.sec.gov" if is_tickers else "data.sec.gov")
        response = self.respond(request) if self.respond else None
        if response is not None:
            return response
        path = _fixture_path(request)
        return httpx.Response(200, content=path.read_bytes()) if path.exists() else _not_found()

    def adapter(self, contact: str | None = CONTACT) -> EdgarAdapter:
        config = Config(_env_file=None, db_path="unused.db", edgar_contact=contact)
        return EdgarAdapter(
            config,
            transport=httpx.MockTransport(self),
            sleep=self.sleeps.append,
            now=lambda: self.now,
            cache_path=self.cache_path,
        )

    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


def _always(status: int, text: str = "") -> Respond:
    return lambda _request: httpx.Response(status, text=text)


def _edited(edit: Callable[[dict[str, Any]], None]) -> Respond:
    """표본을 고쳐서 주는 응답 함수. 표본이 없는 요청은 그대로 둔다."""

    def respond(request: httpx.Request) -> httpx.Response | None:
        path = _fixture_path(request)
        if not path.exists():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        edit(payload)
        return httpx.Response(200, json=payload)

    return respond


def _rows(payload: dict[str, Any], tag: str, space: str = "us-gaap") -> list[dict[str, Any]]:
    """`companyfacts` 표본에서 태그 하나의 값들(고칠 수 있는 원본 목록)."""
    units = payload["facts"][space][tag]["units"]
    return units["shares" if space == "dei" else "USD"]


def _find(
    items: list[FinancialItem], year: int, period: FiscalPeriod, account: Account
) -> FinancialItem | None:
    found = [
        item
        for item in items
        if (item.fiscal_year, item.fiscal_period, item.account) == (year, period, account)
    ]
    assert len(found) <= 1
    return found[0] if found else None


def _value(
    items: list[FinancialItem], year: int, period: FiscalPeriod, account: Account
) -> int | None:
    item = _find(items, year, period, account)
    return item.value if item else None


def _year(items: list[FinancialItem], year: int, account: Account) -> dict[FiscalPeriod, int]:
    return {
        item.fiscal_period: item.value
        for item in items
        if item.fiscal_year == year and item.account == account
    }


# --- 계약 테스트: 공시와 재무 ---


def _drop_accession(payload: dict[str, Any]) -> None:
    payload["filings"]["recent"].pop("accessionNumber")


def _drop_value(payload: dict[str, Any]) -> None:
    _rows(payload, "NetIncomeLoss")[0].pop("val")


@dataclass(frozen=True)
class Target:
    """계약 테스트를 적용할 대상 하나."""

    item_type: type
    key: contract.Key
    fetch: Callable[[EdgarAdapter], list[Any]]
    count: int  # 표본 전체를 받았을 때의 건수
    required: str  # 빼면 `FormatChangedError`가 나야 하는 항목
    drop: Callable[[dict[str, Any]], None]  # 표본에서 `required`를 빼는 함수


TARGETS = {
    # AAPL 표본 16건 가운데 2026년 접수분
    "disclosures": Target(
        Disclosure,
        contract.by_filing,
        lambda adapter: adapter.disclosures(AAPL, SINCE),
        12,
        "accessionNumber",
        _drop_accession,
    ),
    # AAPL FY2024~FY2026: 분기 12개 × 항목 5개
    "financials": Target(
        FinancialItem,
        contract.by_period,
        lambda adapter: adapter.financials(AAPL, 2024),
        60,
        "val",
        _drop_value,
    ),
}


@pytest.fixture(params=list(TARGETS))
def target(request: pytest.FixtureRequest) -> Target:
    return TARGETS[request.param]


def _call(server: FakeEdgar, target: Target) -> contract.Call:
    adapter = server.adapter()
    return lambda: target.fetch(adapter)


def test_contract_normal(target: Target) -> None:
    # 공시도 재무도 회사마다 한 번에 온다. 나눠 오는 응답이 없어 그 상황은 해당하지 않는다
    server = FakeEdgar()
    contract.check_normal(_call(server, target), target.item_type, target.count, target.key)
    assert len(server.requests) == 1


def test_contract_missing_field(target: Target) -> None:
    error = contract.check_missing_field(_call(FakeEdgar(_edited(target.drop)), target))
    assert target.required in error.cause and error.adapter == "edgar"
    assert error.raw_response


@pytest.mark.parametrize("status", [403, 429, 503])
def test_contract_temporary(target: Target, status: int) -> None:
    # 한도를 넘기면 403이나 429가 온다. 둘 다 재시도한다
    server = FakeEdgar(_always(status, "Request Rate Threshold Exceeded"))
    error = contract.check_temporary(_call(server, target), lambda: len(server.requests))
    # 호출 간격(0.2초)을 맞추느라 쉰 것은 빼고 재시도 사이에 쉰 시간만 본다
    assert [seconds for seconds in server.sleeps if seconds >= 1] == list(RETRY_DELAYS)
    assert "Threshold" in (error.raw_response or "")


def test_contract_auth_is_missing_contact(target: Target) -> None:
    # 키가 없는 제공자라 인증 실패는 연락처 없음으로 대신한다
    server = FakeEdgar()
    adapter = server.adapter(contact=None)
    assert adapter.available() is False
    error = contract.check_auth(lambda: target.fetch(adapter))
    assert "EDGAR_CONTACT" in error.cause and server.requests == []


def test_contract_empty_on_404(target: Target) -> None:
    # 404의 본문은 XML이다. JSON으로 읽지 않고 빈 결과로 돌려준다
    server = FakeEdgar(lambda _request: _not_found())
    contract.check_empty(_call(server, target))
    assert len(server.requests) == 1  # 재시도하지 않는다


@pytest.mark.parametrize("status", [400, 401, 301])
def test_unexpected_status_is_format_changed(target: Target, status: int) -> None:
    server = FakeEdgar(_always(status, "<html>오류</html>"))
    error = contract.check_missing_field(_call(server, target))
    assert f"HTTP {status}" in error.cause and len(server.requests) == 1


@pytest.mark.parametrize("body", ["<html>점검 중</html>", "[1, 2]", ""])
def test_non_json_object_is_format_changed(target: Target, body: str) -> None:
    error = contract.check_missing_field(_call(FakeEdgar(_always(200, body)), target))
    assert "JSON" in error.cause


def test_available_with_contact() -> None:
    assert FakeEdgar().adapter().available() is True
    assert FakeEdgar().adapter().name == "edgar"


# --- 요청 형식과 비밀값 ---


def test_every_request_carries_contact_and_encoding(tmp_path: Path) -> None:
    server = FakeEdgar(tmp_path=tmp_path)
    adapter = server.adapter()
    adapter.disclosures(AAPL, SINCE)
    adapter.financials(AAPL, 2024)
    adapter.company(Market.US, "AAPL")
    adapter.check()
    assert server.paths() == [
        "/submissions/CIK0000320193.json",
        "/api/xbrl/companyfacts/CIK0000320193.json",
        "/files/company_tickers.json",
        "/submissions/CIK0000320193.json",
    ]
    for request in server.requests:
        assert request.headers["User-Agent"] == CONTACT
        assert request.headers["Accept-Encoding"] == "gzip, deflate"
        assert not request.url.query


def test_contact_is_masked_in_errors_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    email = CONTACT.split()[1]

    def respond(request: httpx.Request) -> httpx.Response:
        if len(server.requests) <= 1:
            raise httpx.ConnectError(f"{CONTACT} 연결 실패", request=request)
        # 연락처 전체가 아니라 메일 주소만 되돌아오는 경우도 가린다
        return httpx.Response(400, text=f"Undeclared automated tool: {email}")

    server = FakeEdgar(respond)
    with caplog.at_level(logging.DEBUG), pytest.raises(FormatChangedError) as info:
        server.adapter().disclosures(AAPL, SINCE)
    error = info.value
    for text in (str(error), error.cause, error.raw_response or "", caplog.text):
        assert CONTACT not in text and email not in text
    assert MASK in (error.raw_response or "")
    assert "연결 실패" in caplog.text and MASK in caplog.text


def test_contact_is_masked_after_retries() -> None:
    server = FakeEdgar(_always(403, f"blocked: {CONTACT}"))
    with pytest.raises(TemporaryError) as info:
        server.adapter().financials(AAPL, 2024)
    assert CONTACT not in (info.value.raw_response or "") and MASK in (
        info.value.raw_response or ""
    )


def test_contact_that_cannot_be_a_header_raises_auth() -> None:
    server = FakeEdgar()
    adapter = server.adapter(contact="홍길동 someone@example.com")
    with pytest.raises(AuthError) as info:
        adapter.disclosures(AAPL, SINCE)
    assert "홍길동" not in str(info.value) and server.requests == []


@pytest.mark.parametrize("corp_id", ["", "AAPL", "../0000320193", "12345678901"])
def test_non_cik_identifier_is_not_supported(target: Target, corp_id: str) -> None:
    server = FakeEdgar()
    adapter = server.adapter()
    fetch = adapter.disclosures if target.item_type is Disclosure else adapter.financials
    with pytest.raises(NotSupportedError):
        fetch(corp_id, SINCE if target.item_type is Disclosure else 2024)  # type: ignore[arg-type]
    assert server.requests == []


def test_short_cik_is_padded() -> None:
    server = FakeEdgar()
    assert len(server.adapter().disclosures("320193", SINCE)) == 12
    assert server.paths() == ["/submissions/CIK0000320193.json"]


# --- 공시 ---


def test_disclosures_converts_rows() -> None:
    items = FakeEdgar().adapter().disclosures(AAPL, LONG_AGO)
    assert len(items) == 16
    by_id = {item.source_id: item for item in items}
    assert by_id["0000320193-26-000026"] == Disclosure(
        source_id="0000320193-26-000026",
        title="10-K",
        form_type="10-K",
        filed_at=dt.datetime(2026, 11, 3, 13, 5, 15, tzinfo=dt.UTC),
        # 주소의 CIK는 앞의 0을 떼고 접수번호는 하이픈을 뗀다
        url="https://www.sec.gov/Archives/edgar/data/320193/000032019326000026/aapl-20260926.htm",
    )
    assert all(item.filed_at.utcoffset() == dt.timedelta(0) for item in items)
    forms = {item.form_type for item in items}
    assert {"10-K", "10-Q", "8-K", "8-K/A", "3", "4", "144", "SC 13G/A", "SCHEDULE 13G/A"} == forms


def test_disclosures_insider_form_url_keeps_xsl_prefix() -> None:
    items = FakeEdgar().adapter().disclosures(AAPL, SINCE)
    form4 = next(item for item in items if item.source_id == "0001140361-26-049485")
    assert (form4.form_type, form4.title) == ("4", "FORM 4")
    # 접두사가 붙은 문서는 사람이 읽는 화면이다. 받은 그대로 쓴다
    assert form4.url == (
        "https://www.sec.gov/Archives/edgar/data/320193/000114036126049485/xslF345X06/form4.xml"
    )


def test_disclosures_title_falls_back_to_form() -> None:
    items = FakeEdgar().adapter().disclosures(AAPL, SINCE)
    by_id = {item.source_id: item for item in items}
    # 문서 설명이 빈 건은 서식 이름이 제목이다
    assert by_id["0001950047-26-012600"].title == "144"
    assert by_id["0001140361-26-042798"].title == "8-K"
    assert by_id["0000102909-26-000630"].title == "SCHEDULE 13G/A"


def test_disclosures_empty_document_uses_index_page() -> None:
    items = FakeEdgar().adapter().disclosures(SPY, LONG_AGO)
    assert len(items) == 6
    oldest = items[0]
    assert (oldest.form_type, oldest.title) == ("SC 13G", "INITIAL FILING")
    assert oldest.url == (
        "https://www.sec.gov/Archives/edgar/data/884394/000089542199000205/"
        "0000895421-99-000205-index.htm"
    )
    assert sum(item.url.endswith("-index.htm") for item in items) == 3


def test_disclosures_skips_holding_reports_filed_by_the_company_itself() -> None:
    # JPM 표본 9건: 자기 CIK로 시작하는 13G/A 2건(JPM이 다른 회사 지분에 대해 낸 보고)만 빠진다
    items = FakeEdgar().adapter().disclosures(JPM, LONG_AGO)
    by_id = {item.source_id: item.form_type for item in items}
    assert "0000019617-26-000421" not in by_id and "0000019617-26-000420" not in by_id
    assert by_id == {
        "0000102909-26-001711": "SCHEDULE 13G/A",  # 남이 JPM 지분에 대해 낸 보고
        "0002100119-26-000693": "SCHEDULE 13G",
        "0001193125-26-410213": "SCHEDULE 13D/A",  # 제출 대행사 번호는 구분할 수 없어 남긴다
        "0001628280-26-069523": "10-Q",
        "0000019617-26-000424": "8-K",  # 자기 CIK로 시작해도 지분 보고가 아니면 남는다
        "0001193125-26-497514": "8-K",
        "0001213900-26-132638": "424B2",
    }


def test_disclosures_holding_report_filter_uses_padded_cik() -> None:
    # 식별자를 짧게 넘겨도 10자리로 채워 접수번호와 비교한다
    items = FakeEdgar().adapter().disclosures("19617", LONG_AGO)
    assert len(items) == 7


@pytest.mark.parametrize(
    ("form", "accession", "own"),
    [
        ("SCHEDULE 13G", "0000019617-26-000001", True),
        ("SCHEDULE 13D/A", "0000019617-26-000001", True),
        ("SC 13G", "0000019617-24-000001", True),  # 2024년까지의 옛 표기
        ("SC 13D/A", "0000019617-24-000001", True),
        ("SCHEDULE 13G", "0000102909-26-000001", False),
        ("8-K", "0000019617-26-000001", False),
        ("10-K/A", "0000019617-26-000001", False),
        ("13F-HR", "0000019617-26-000001", False),  # 앞부분만 같은 서식은 다른 것이다
        ("SCHEDULE 13G", "0001961700-26-000001", False),
    ],
)
def test_is_own_holding_report(form: str, accession: str, own: bool) -> None:
    item = Disclosure(
        source_id=accession, title=form, form_type=form, filed_at=NOW, url="https://www.sec.gov/"
    )
    assert edgar._is_own_holding_report(item, JPM) is own


def test_disclosures_since_is_inclusive_and_uses_acceptance_time() -> None:
    adapter = FakeEdgar().adapter()
    accepted = dt.datetime(2026, 12, 17, 23, 33, 55, tzinfo=dt.UTC)
    ids = [item.source_id for item in adapter.disclosures(AAPL, accepted)]
    assert ids == ["0001140361-26-048649", "0001950047-26-012600", "0001140361-26-049485"]
    later = adapter.disclosures(AAPL, accepted + dt.timedelta(seconds=1))
    assert [item.source_id for item in later] == ids[1:]
    # 다른 시간대로 넘겨도 같은 시각이면 결과가 같다
    kst = accepted.astimezone(dt.timezone(dt.timedelta(hours=9)))
    assert [item.source_id for item in adapter.disclosures(AAPL, kst)] == ids


def test_disclosures_reads_recent_only() -> None:
    # 표본의 `files`에 옛 공시 파일이 적혀 있어도 따라가지 않는다
    server = FakeEdgar()
    server.adapter().disclosures(AAPL, LONG_AGO)
    assert server.paths() == ["/submissions/CIK0000320193.json"]


def test_disclosures_dedupes_repeated_rows() -> None:
    def repeat(payload: dict[str, Any]) -> None:
        for column in payload["filings"]["recent"].values():
            column.append(column[0])

    assert len(FakeEdgar(_edited(repeat)).adapter().disclosures(AAPL, SINCE)) == 12


def test_disclosures_future_since_returns_empty_without_calling() -> None:
    server = FakeEdgar()
    assert server.adapter().disclosures(AAPL, NOW + dt.timedelta(seconds=1)) == []
    assert server.requests == []


def test_disclosures_rejects_naive_since() -> None:
    with pytest.raises(ValueError, match="시간대"):
        FakeEdgar().adapter().disclosures(AAPL, dt.datetime(2026, 12, 1))


def test_disclosures_unknown_company_is_empty() -> None:
    assert FakeEdgar().adapter().disclosures("0000000000", LONG_AGO) == []


@pytest.mark.parametrize(
    ("column", "value", "cause"),
    [
        ("acceptanceDateTime", "20261223233100", "acceptanceDateTime"),
        ("acceptanceDateTime", None, "acceptanceDateTime"),
        ("accessionNumber", "0001140361-26", "accessionNumber"),
        ("form", "", "form"),
        ("primaryDocument", None, "primaryDocument"),
    ],
)
def test_disclosures_bad_value_is_format_changed(column: str, value: Any, cause: str) -> None:
    def spoil(payload: dict[str, Any]) -> None:
        payload["filings"]["recent"][column][0] = value

    with pytest.raises(FormatChangedError, match=cause):
        FakeEdgar(_edited(spoil)).adapter().disclosures(AAPL, SINCE)


def test_disclosures_uneven_columns_are_format_changed() -> None:
    def shorten(payload: dict[str, Any]) -> None:
        payload["filings"]["recent"]["form"].pop()

    with pytest.raises(FormatChangedError, match="길이"):
        FakeEdgar(_edited(shorten)).adapter().disclosures(AAPL, SINCE)


def test_disclosures_missing_recent_is_format_changed() -> None:
    def drop(payload: dict[str, Any]) -> None:
        payload["filings"].pop("recent")

    with pytest.raises(FormatChangedError, match=r"filings\.recent"):
        FakeEdgar(_edited(drop)).adapter().disclosures(AAPL, SINCE)


# --- 재무 ---


def test_financials_fiscal_year_and_fourth_quarter() -> None:
    items = FakeEdgar().adapter().financials(AAPL, 2024)
    # 4분기 = 연간(391,035) − 앞 세 분기. 사전 확인: 119.6 / 90.8 / 85.8 / 94.9
    assert _year(items, 2024, Account.REVENUE) == {
        Q1: 119_575_000_000,
        Q2: 90_753_000_000,
        Q3: 85_777_000_000,
        Q4: 94_930_000_000,
    }
    assert sum(_year(items, 2024, Account.REVENUE).values()) == 391_035_000_000
    assert _year(items, 2025, Account.REVENUE) == {
        Q1: 124_300_000_000,
        Q2: 95_359_000_000,
        Q3: 94_036_000_000,
        Q4: 102_466_000_000,
    }
    assert list(_year(items, 2024, Account.NET_INCOME).values()) == [
        33_916_000_000,
        23_636_000_000,
        21_448_000_000,
        14_736_000_000,
    ]
    assert _value(items, 2026, Q4, Account.OPERATING_INCOME) == 35_631_000_000
    # 4분기를 만든 해에는 연간 값을 따로 돌려주지 않는다
    assert not [item for item in items if item.fiscal_period == FY]
    assert {item.currency for item in items} == {"USD"}


def test_financials_period_ends_follow_company_calendar() -> None:
    items = FakeEdgar().adapter().financials(AAPL, 2023)
    ends = {(item.fiscal_year, item.fiscal_period): item.period_end for item in items}
    assert ends == {
        # 9월 결산: 2022-09-25~12-31은 FY2023 1분기다
        (2023, Q1): dt.date(2022, 12, 31),
        (2023, Q2): dt.date(2023, 4, 1),
        (2023, Q3): dt.date(2023, 7, 1),
        (2023, Q4): dt.date(2023, 9, 30),
        (2024, Q1): dt.date(2023, 12, 30),
        (2024, Q2): dt.date(2024, 3, 30),
        (2024, Q3): dt.date(2024, 6, 29),
        (2024, Q4): dt.date(2024, 9, 28),
        (2025, Q1): dt.date(2024, 12, 28),
        (2025, Q2): dt.date(2025, 3, 29),
        (2025, Q3): dt.date(2025, 6, 28),
        (2025, Q4): dt.date(2025, 9, 27),
        (2026, Q1): dt.date(2025, 12, 27),
        (2026, Q2): dt.date(2026, 3, 28),
        (2026, Q3): dt.date(2026, 6, 27),
        (2026, Q4): dt.date(2026, 9, 26),
    }


def test_financials_balance_items_are_period_end_values() -> None:
    items = FakeEdgar().adapter().financials(AAPL, 2024)
    assert _value(items, 2024, Q4, Account.EQUITY) == 56_950_000_000
    assert _value(items, 2026, Q1, Account.EQUITY) == 88_190_000_000
    # 주식 수는 표지의 값이다. 기말(2026-09-26) 뒤 가장 가까운 2026-10-23의 값을 쓴다
    assert _value(items, 2026, Q4, Account.SHARES) == 14_532_182_000
    assert _value(items, 2026, Q3, Account.SHARES) == 14_594_180_000


def test_financials_january_year_end_and_year_in_progress() -> None:
    items = FakeEdgar().adapter().financials(NVDA, 2025)
    # 1월 결산: FY2025는 2024-01-29~2025-01-26이다. 사전 확인: 26.04 / 30.04 / 35.08 / 39.33
    assert _year(items, 2025, Account.REVENUE) == {
        Q1: 26_044_000_000,
        Q2: 30_040_000_000,
        Q3: 35_082_000_000,
        Q4: 39_331_000_000,
    }
    third = _find(items, 2026, Q3, Account.REVENUE)
    assert third is not None and third.period_end == dt.date(2025, 10, 26)
    assert third.value == 57_006_000_000
    # 연간 값이 아직 없는 해는 직전 연간 구간의 끝(2026-01-25)에서 이어 센다
    in_progress = {
        item.fiscal_period: item.period_end
        for item in items
        if item.fiscal_year == 2027 and item.account == Account.REVENUE
    }
    assert in_progress == {
        Q1: dt.date(2026, 4, 26),
        Q2: dt.date(2026, 7, 26),
        Q3: dt.date(2026, 10, 25),
    }
    assert _value(items, 2027, Q3, Account.NET_INCOME) == 65_287_000_000
    assert _value(items, 2027, Q3, Account.EQUITY) == 266_666_000_000
    assert _value(items, 2027, Q3, Account.SHARES) == 24_000_000_000
    assert max(item.fiscal_year for item in items) == 2027


def test_financials_start_year_is_fiscal_year() -> None:
    adapter = FakeEdgar().adapter()
    assert {item.fiscal_year for item in adapter.financials(NVDA, 2026)} == {2026, 2027}
    assert len(adapter.financials(NVDA, 2027)) == 15
    assert adapter.financials(NVDA, 2028) == []


def test_financials_merges_revenue_tags_by_period() -> None:
    # FY2018 표본은 1~3분기가 `SalesRevenueNet`, 4분기가 `Revenues`, 연간이 지금 태그에 있다
    items = FakeEdgar().adapter().financials(AAPL, 2018)
    assert _year(items, 2018, Account.REVENUE) == {
        Q1: 88_293_000_000,
        Q2: 61_137_000_000,
        Q3: 53_265_000_000,
        Q4: 62_900_000_000,  # 분기 값 네 개가 다 있으면 받은 값을 그대로 쓴다
    }
    assert sum(_year(items, 2018, Account.REVENUE).values()) == 265_595_000_000


def test_financials_prefers_earlier_tag_for_same_period() -> None:
    def add(payload: dict[str, Any]) -> None:
        current = next(row for row in _rows(payload, REVENUE_NOW) if row["end"] == "2024-12-28")
        # 같은 기간이 뒤 순서의 태그에 더 늦게 제출되어 있어도 앞 순서의 태그를 쓴다
        _rows(payload, "Revenues").append(current | {"val": 1, "filed": "2026-12-01"})

    items = FakeEdgar(_edited(add)).adapter().financials(AAPL, 2025)
    assert _value(items, 2025, Q1, Account.REVENUE) == 124_300_000_000


def test_financials_picks_latest_filed_value() -> None:
    quarter = ("2024-03-31", "2024-06-29")

    def restate(payload: dict[str, Any]) -> None:
        rows = _rows(payload, "NetIncomeLoss")
        same = [row for row in rows if (row.get("start"), row["end"]) == quarter]
        assert [row["filed"] for row in same] == ["2024-08-02", "2025-08-01"]
        same[0]["val"] = 1  # 처음 제출한 값
        same[1]["val"] = 21_000_000_000  # 다음 해 보고서의 비교 수치로 고쳐 적은 값
        rows.reverse()  # 순서에 기대지 않는다

    items = FakeEdgar(_edited(restate)).adapter().financials(AAPL, 2024)
    assert _value(items, 2024, Q3, Account.NET_INCOME) == 21_000_000_000
    # 4분기는 고친 값으로 다시 계산된다
    assert _value(items, 2024, Q4, Account.NET_INCOME) == 14_736_000_000 + 448_000_000


def test_financials_ignores_values_from_proxy_statements() -> None:
    # JPM 표본: 2025년 순이익이 10-K에는 57,048, 더 늦게 낸 `DEF 14A`에는 반올림한 57,000이다
    server = FakeEdgar()
    payload = json.loads((FIXTURES / f"companyfacts_{JPM}.json").read_text(encoding="utf-8"))
    annual = [row for row in _rows(payload, "NetIncomeLoss") if row.get("start") == "2025-01-01"]
    annual = [row for row in annual if row["end"] == "2025-12-31"]
    assert [(row["form"], row["val"]) for row in annual] == [
        ("10-K", 57_048_000_000),
        ("DEF 14A", 57_000_000_000),
    ]
    items = server.adapter().financials(JPM, 2025)
    assert sum(_year(items, 2025, Account.NET_INCOME).values()) == 57_048_000_000
    assert _value(items, 2025, Q4, Account.NET_INCOME) == 13_025_000_000


def test_financials_ignores_fy_and_fp_of_the_carrying_report() -> None:
    expected = FakeEdgar().adapter().financials(AAPL, 2023)

    def scramble(payload: dict[str, Any]) -> None:
        for space in payload["facts"].values():
            for node in space.values():
                for rows in node["units"].values():
                    for row in rows:
                        row |= {"fy": 1999, "fp": "Q2"}
                        row.pop("frame", None)

    assert FakeEdgar(_edited(scramble)).adapter().financials(AAPL, 2023) == expected


def test_financials_bank_has_no_operating_income() -> None:
    items = FakeEdgar().adapter().financials(JPM, 2025)
    assert not [item for item in items if item.account == Account.OPERATING_INCOME]
    # 매출은 `RevenuesNetOfInterestExpense`(순영업수익)다
    assert _year(items, 2025, Account.REVENUE) == {
        Q1: 45_310_000_000,
        Q2: 44_912_000_000,
        Q3: 46_427_000_000,
        Q4: 182_447_000_000 - 45_310_000_000 - 44_912_000_000 - 46_427_000_000,
    }
    assert _year(items, 2026, Account.REVENUE) == {
        Q1: 49_836_000_000,
        Q2: 57_347_000_000,
        Q3: 50_172_000_000,
    }
    assert _value(items, 2025, Q4, Account.EQUITY) == 362_438_000_000
    assert _value(items, 2026, Q3, Account.SHARES) == 2_655_609_509
    assert len(items) == 28


def test_financials_missing_quarter_returns_annual_only_for_that_account() -> None:
    def drop(payload: dict[str, Any]) -> None:
        rows = _rows(payload, REVENUE_NOW)
        rows[:] = [
            row for row in rows if (row["start"], row["end"]) != ("2024-12-29", "2025-03-29")
        ]

    items = FakeEdgar(_edited(drop)).adapter().financials(AAPL, 2025)
    # 분기 값이 세 개가 아니면 4분기를 만들 수 없다. 매출만 연간 값 하나로 돌려준다
    assert _year(items, 2025, Account.REVENUE) == {FY: 416_161_000_000}
    annual = _find(items, 2025, FY, Account.REVENUE)
    assert annual is not None and annual.period_end == dt.date(2025, 9, 27)
    assert list(_year(items, 2025, Account.NET_INCOME)) == [Q1, Q2, Q3, Q4]
    # 잔액 항목은 손익이 연간뿐이어도 분기마다 있다
    assert list(_year(items, 2025, Account.EQUITY)) == [Q1, Q2, Q3, Q4]
    assert _year(items, 2026, Account.REVENUE)[Q4] == 114_477_000_000


def test_financials_annual_only_company_returns_fy_and_q4_balance() -> None:
    def annual_only(payload: dict[str, Any]) -> None:
        for tag in (REVENUE_NOW, "Revenues", "SalesRevenueNet", "OperatingIncomeLoss"):
            rows = _rows(payload, tag)
            rows[:] = [row for row in rows if row["end"] == "2025-09-27" and "frame" in row]
        _rows(payload, "NetIncomeLoss").clear()

    items = FakeEdgar(_edited(annual_only)).adapter().financials(AAPL, 2000)
    assert {(item.fiscal_period, item.account): item.value for item in items} == {
        (FY, Account.REVENUE): 416_161_000_000,
        (FY, Account.OPERATING_INCOME): 133_050_000_000,
        (Q4, Account.EQUITY): 73_733_000_000,
        (Q4, Account.SHARES): 14_776_353_000,
    }
    assert {item.fiscal_year for item in items} == {2025}


def test_financials_shares_must_be_within_sixty_days_of_period_end() -> None:
    def shift(payload: dict[str, Any]) -> None:
        for row in _rows(payload, "EntityCommonStockSharesOutstanding", "dei"):
            if row["end"] == "2026-10-23":  # 기말 2026-09-26의 27일 뒤
                row["end"] = "2026-11-26"  # 61일 뒤
            elif row["end"] == "2026-07-17":  # 기말 2026-06-27의 20일 뒤
                row["end"] = "2026-08-26"  # 60일 뒤

    items = FakeEdgar(_edited(shift)).adapter().financials(AAPL, 2026)
    assert _find(items, 2026, Q4, Account.SHARES) is None
    assert _value(items, 2026, Q3, Account.SHARES) == 14_594_180_000
    assert _value(items, 2026, Q4, Account.EQUITY) == 112_093_000_000


def test_financials_foreign_filer_without_us_gaap_is_empty() -> None:
    server = FakeEdgar()
    payload = json.loads((FIXTURES / f"companyfacts_{TSM}.json").read_text(encoding="utf-8"))
    assert set(payload["facts"]) == {"dei", "ifrs-full"}
    assert server.adapter().financials(TSM, 2020) == []


def test_financials_etf_404_is_empty() -> None:
    server = FakeEdgar()
    assert server.adapter().financials(SPY, 2020) == []
    assert server.paths() == ["/api/xbrl/companyfacts/CIK0000884394.json"]


def test_financials_reads_usd_unit_only() -> None:
    def other_currency(payload: dict[str, Any]) -> None:
        for tag in (REVENUE_NOW, "Revenues", "SalesRevenueNet"):
            units = payload["facts"]["us-gaap"][tag]["units"]
            units["TWD"] = units.pop("USD")

    items = FakeEdgar(_edited(other_currency)).adapter().financials(AAPL, 2024)
    assert not [item for item in items if item.account == Account.REVENUE]
    assert _value(items, 2024, Q4, Account.NET_INCOME) == 14_736_000_000


@pytest.mark.parametrize(
    ("field", "value", "cause"),
    [
        ("val", "1,000", "val"),
        ("val", True, "val"),
        ("end", "2024/06/29", "end"),
        ("filed", None, "filed"),
        ("form", None, "form"),
    ],
)
def test_financials_bad_value_is_format_changed(field: str, value: Any, cause: str) -> None:
    def spoil(payload: dict[str, Any]) -> None:
        next(row for row in _rows(payload, "NetIncomeLoss") if "start" in row)[field] = value

    with pytest.raises(FormatChangedError, match=cause):
        FakeEdgar(_edited(spoil)).adapter().financials(AAPL, 2024)


def test_financials_missing_facts_is_format_changed() -> None:
    def drop(payload: dict[str, Any]) -> None:
        payload.pop("facts")

    with pytest.raises(FormatChangedError, match="facts"):
        FakeEdgar(_edited(drop)).adapter().financials(AAPL, 2024)


def test_financials_missing_units_is_format_changed() -> None:
    def drop(payload: dict[str, Any]) -> None:
        payload["facts"]["us-gaap"]["StockholdersEquity"].pop("units")

    with pytest.raises(FormatChangedError, match="units"):
        FakeEdgar(_edited(drop)).adapter().financials(AAPL, 2024)


# --- 기업 조회 ---


def test_company_finds_ticker_and_caches(tmp_path: Path) -> None:
    server = FakeEdgar(tmp_path=tmp_path)
    adapter = server.adapter()
    assert adapter.company(Market.US, "AAPL") == Company(name="Apple Inc.", identifier=AAPL)
    assert adapter.company(Market.US, " nvda ") == Company(name="NVIDIA CORP", identifier=NVDA)
    # 식별자는 10자리로 채운 CIK다
    assert adapter.company(Market.US, "JPM") == Company(name="JPMORGAN CHASE & CO", identifier=JPM)
    assert adapter.company(Market.US, "QQQ") is None  # 일부 ETF는 목록에 없다
    assert server.paths() == ["/files/company_tickers.json"]  # 목록은 한 번만 받는다
    saved = server.cache_path.read_text(encoding="utf-8")
    assert set(json.loads(saved)["companies"]) == {
        "AAPL",
        "GOOGL",
        "GOOG",
        "NVDA",
        "BRK-B",
        "JPM",
        "TSM",
        "SPY",
    }
    assert CONTACT not in saved
    # 새로 만든 어댑터도 저장된 파일을 쓴다
    assert server.adapter().company(Market.US, "SPY") == Company(
        name="SPDR S&P 500 ETF TRUST", identifier=SPY
    )
    assert len(server.requests) == 1


@pytest.mark.parametrize("code", ["BRK.B", "BRK-B", "brk.b"])
def test_company_dot_in_ticker_is_hyphen(tmp_path: Path, code: str) -> None:
    found = FakeEdgar(tmp_path=tmp_path).adapter().company(Market.US, code)
    assert found == Company(name="BERKSHIRE HATHAWAY INC", identifier="0001067983")


def test_company_refreshes_cache_after_seven_days(tmp_path: Path) -> None:
    server = FakeEdgar(tmp_path=tmp_path)
    adapter = server.adapter()
    adapter.company(Market.US, "AAPL")
    server.now = NOW + dt.timedelta(days=7)
    adapter.company(Market.US, "AAPL")
    assert len(server.requests) == 1  # 7일까지는 그대로 쓴다
    server.now = NOW + dt.timedelta(days=7, seconds=1)
    assert adapter.company(Market.US, "AAPL") == Company(name="Apple Inc.", identifier=AAPL)
    assert len(server.requests) == 2
    saved = json.loads(server.cache_path.read_text(encoding="utf-8"))
    assert dt.datetime.fromisoformat(saved["fetched_at"]) == server.now


def test_company_refetches_broken_cache(tmp_path: Path) -> None:
    server = FakeEdgar(tmp_path=tmp_path)
    server.cache_path.parent.mkdir(parents=True)
    server.cache_path.write_text("{깨진 파일", encoding="utf-8")
    assert server.adapter().company(Market.US, "AAPL") is not None
    assert len(server.requests) == 1
    assert "AAPL" in json.loads(server.cache_path.read_text(encoding="utf-8"))["companies"]


def test_company_cache_write_failure_only_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server = FakeEdgar(tmp_path=tmp_path)
    server.cache_path.parent.parent.mkdir(parents=True, exist_ok=True)
    server.cache_path.parent.write_text("폴더 자리에 파일", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        found = server.adapter().company(Market.US, "AAPL")
    assert found == Company(name="Apple Inc.", identifier=AAPL)
    assert "저장하지 못했습니다" in caplog.text


def test_company_rejects_other_market(tmp_path: Path) -> None:
    server = FakeEdgar(tmp_path=tmp_path)
    with pytest.raises(NotSupportedError):
        server.adapter().company(Market.KR, "005930")
    assert server.requests == []


def test_company_without_contact_raises_auth(tmp_path: Path) -> None:
    server = FakeEdgar(tmp_path=tmp_path)
    with pytest.raises(AuthError):
        server.adapter(contact=None).company(Market.US, "AAPL")
    assert server.requests == [] and not server.cache_path.exists()


@pytest.mark.parametrize(
    ("status", "body", "error_type"),
    [
        (200, "{}", FormatChangedError),  # 한 곳도 없다
        (200, '{"0": {"cik_str": 320193, "title": "Apple Inc."}}', FormatChangedError),
        (200, '{"0": {"cik_str": "CIK", "ticker": "AAPL", "title": "Apple"}}', FormatChangedError),
        (200, '{"0": [320193, "AAPL"]}', FormatChangedError),
        (200, "<html></html>", FormatChangedError),
        (404, "<Error/>", FormatChangedError),  # 목록 자체가 없는 것은 빈 결과가 아니다
        (403, "blocked", TemporaryError),
    ],
)
def test_company_failures_do_not_write_cache(
    tmp_path: Path, status: int, body: str, error_type: type[AdapterError]
) -> None:
    server = FakeEdgar(_always(status, body), tmp_path)
    with pytest.raises(error_type):
        server.adapter().company(Market.US, "AAPL")
    assert not server.cache_path.exists()


# --- 점검 ---


def test_check_calls_aapl_submissions_once() -> None:
    server = FakeEdgar()
    server.adapter().check()
    assert server.paths() == ["/submissions/CIK0000320193.json"]


def test_check_raises_on_failures() -> None:
    with pytest.raises(AuthError):
        FakeEdgar().adapter(contact=None).check()
    with pytest.raises(FormatChangedError, match="404"):
        FakeEdgar(lambda _request: _not_found()).adapter().check()
    with pytest.raises(FormatChangedError, match="accessionNumber"):
        FakeEdgar(_edited(_drop_accession)).adapter().check()

    def spoil_oldest(payload: dict[str, Any]) -> None:
        payload["filings"]["recent"]["acceptanceDateTime"][-1] = "어제"

    # 점검은 기준 시각 없이 모든 행을 본다
    with pytest.raises(FormatChangedError, match="acceptanceDateTime"):
        FakeEdgar(_edited(spoil_oldest)).adapter().check()


# --- QA 보완: 52·53주 결산, 드문 값, 가리기 ---


def _income(start: str, end: str, value: int, form: str = "10-Q") -> dict[str, Any]:
    return {"start": start, "end": end, "val": value, "form": form, "filed": end}


def _facts(net_income: list[dict[str, Any]], equity_days: tuple[str, ...] = ()) -> Respond:
    """순이익 구간과 자본 시점만 있는 `companyfacts` 응답."""
    equity = [{"end": day, "val": 500, "form": "10-K", "filed": day} for day in equity_days]
    gaap = {
        "NetIncomeLoss": {"units": {"USD": net_income}},
        "StockholdersEquity": {"units": {"USD": equity}},
    }
    return lambda _request: httpx.Response(200, json={"facts": {"us-gaap": gaap}})


# 일요일에 끝나는 52주 결산. 2022 회계연도는 2023-01-01에, 2023 회계연도는 2023-12-31에 끝난다
WEEK_YEARS = [
    _income("2022-01-03", "2023-01-01", 1000, "10-K"),
    _income("2022-01-03", "2022-04-03", 100),
    _income("2022-04-04", "2022-07-03", 200),
    _income("2022-07-04", "2022-10-02", 300),
    _income("2023-01-02", "2023-12-31", 2000, "10-K"),
    _income("2023-01-02", "2023-04-02", 110),
    _income("2023-04-03", "2023-07-02", 220),
    _income("2023-07-03", "2023-10-01", 330),
]


def test_financials_year_ending_in_first_week_of_january_is_previous_fiscal_year() -> None:
    progress = [_income("2024-01-01", "2024-03-31", 150)]  # 연간 값이 아직 없는 해
    respond = _facts(WEEK_YEARS + progress, ("2023-01-01", "2023-12-31"))
    items = FakeEdgar(respond).adapter().financials(AAPL, 2000)
    income = {
        (item.fiscal_year, item.fiscal_period): (item.period_end, item.value)
        for item in items
        if item.account == Account.NET_INCOME
    }
    assert income == {
        (2022, Q1): (dt.date(2022, 4, 3), 100),
        (2022, Q2): (dt.date(2022, 7, 3), 200),
        (2022, Q3): (dt.date(2022, 10, 2), 300),
        (2022, Q4): (dt.date(2023, 1, 1), 400),  # 두 해가 같은 회계연도로 겹치지 않는다
        (2023, Q1): (dt.date(2023, 4, 2), 110),
        (2023, Q2): (dt.date(2023, 7, 2), 220),
        (2023, Q3): (dt.date(2023, 10, 1), 330),
        (2023, Q4): (dt.date(2023, 12, 31), 1340),
        (2024, Q1): (dt.date(2024, 3, 31), 150),
    }
    equity = {
        (item.fiscal_year, item.fiscal_period): item.period_end
        for item in items
        if item.account == Account.EQUITY
    }
    assert equity == {(2022, Q4): dt.date(2023, 1, 1), (2023, Q4): dt.date(2023, 12, 31)}
    # 시작 회계연도로 거를 때도 같은 기준이다
    later = FakeEdgar(respond).adapter().financials(AAPL, 2023)
    assert {item.fiscal_year for item in later} == {2023, 2024}


def test_financials_year_in_progress_follows_january_year_end() -> None:
    # 직전 연간 구간이 2023-01-01에 끝났으면(2022 회계연도) 이어지는 분기는 2023 회계연도다
    items = FakeEdgar(_facts(WEEK_YEARS[:4] + WEEK_YEARS[5:])).adapter().financials(AAPL, 2000)
    assert _year(items, 2023, Account.NET_INCOME) == {Q1: 110, Q2: 220, Q3: 330}
    assert max(item.fiscal_year for item in items) == 2023


def test_financials_two_annual_spans_in_one_fiscal_year_are_format_changed() -> None:
    rows = [
        _income("2021-01-09", "2022-01-08", 1000, "10-K"),  # 2022 회계연도
        _income("2022-01-09", "2022-12-31", 2000, "10-K"),  # 이것도 2022 회계연도
    ]
    with pytest.raises(FormatChangedError, match="연간 구간이 둘") as info:
        FakeEdgar(_facts(rows)).adapter().financials(AAPL, 2000)
    assert "2022-01-08" in (info.value.raw_response or "")


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e999", "1" + "0" * 30])
def test_financials_non_finite_or_huge_value_is_format_changed(literal: str) -> None:
    marker = 123_456_789_123_456_789

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(_fixture_path(request).read_text(encoding="utf-8"))
        next(row for row in _rows(payload, "NetIncomeLoss") if "start" in row)["val"] = marker
        return httpx.Response(200, text=json.dumps(payload).replace(str(marker), literal))

    with pytest.raises(FormatChangedError, match="val"):
        FakeEdgar(respond).adapter().financials(AAPL, 2024)


def test_successful_responses_are_not_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    # 재무 응답은 수 MB다. 가린 원본은 오류일 때만 만든다
    server = FakeEdgar()
    adapter = server.adapter()
    sanitized: list[str] = []
    monkeypatch.setattr(adapter._caller, "sanitize", lambda text: sanitized.append(text) or text)
    assert adapter.financials(AAPL, 2024) and adapter.disclosures(AAPL, SINCE)
    assert adapter.financials(SPY, 2024) == []  # 404
    adapter.check()
    assert sanitized == []
    server.respond = _always(400, "bad request")
    with pytest.raises(FormatChangedError):
        adapter.financials(AAPL, 2024)
    assert sanitized == ["bad request"]


@pytest.mark.parametrize(
    "contact",
    [
        "Tester (mailto:Someone@Example.com)",
        "Tester <Someone@Example.com>",
        "Tester/1.0;Someone@Example.com;",
    ],
)
def test_email_inside_contact_is_masked_alone(contact: str) -> None:
    echoed = "Undeclared tool: Someone@Example.com, someone@example.com"
    server = FakeEdgar(_always(400, echoed))
    with pytest.raises(FormatChangedError) as info:
        server.adapter(contact=contact).disclosures(AAPL, SINCE)
    raw = info.value.raw_response or ""
    assert "example.com" not in raw.lower() and raw.count(MASK) == 2
    assert server.requests[0].headers["User-Agent"] == contact


@pytest.mark.parametrize(
    "companies",
    [
        {"AAPL": "Apple Inc."},  # 값이 객체가 아니다
        {"AAPL": {"name": "Apple Inc."}},  # CIK가 없다
        {"AAPL": {"cik": 320193, "name": "Apple Inc."}},
        {},
        ["AAPL"],
    ],
)
def test_company_refetches_cache_of_other_shape(
    tmp_path: Path, companies: Any, caplog: pytest.LogCaptureFixture
) -> None:
    server = FakeEdgar(tmp_path=tmp_path)
    server.cache_path.parent.mkdir(parents=True)
    saved = {"fetched_at": NOW.isoformat(), "companies": companies}
    server.cache_path.write_text(json.dumps(saved), encoding="utf-8")
    adapter = server.adapter()
    with caplog.at_level(logging.WARNING):
        found = adapter.company(Market.US, "AAPL")
    assert found == Company(name="Apple Inc.", identifier=AAPL)
    assert "다시 받습니다" in caplog.text
    # 다시 받은 목록으로 바꿔 놓아 다음 조회는 파일을 쓴다
    assert adapter.company(Market.US, "NVDA") == Company(name="NVIDIA CORP", identifier=NVDA)
    assert len(server.requests) == 1
