import copy
import datetime as dt
import io
import json
import logging
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import httpx
import pytest

from alpha_desk.adapters import dart
from alpha_desk.adapters.dart import DartAdapter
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

FIXTURES = Path(__file__).parent / "fixtures" / "dart"
API_KEY = "DARTKEY-FOR-TEST"
NOW = dt.datetime(2026, 12, 26, 3, 0, tzinfo=dt.UTC)  # 한국시간 12-26 12:00
SINCE = dt.datetime(2026, 12, 1, 16, 0, tzinfo=dt.UTC)  # 한국시간 12-02 01:00
KST = dt.timezone(dt.timedelta(hours=9))
SAMSUNG = "00126380"
KB = "00688996"
SHELL = "00158149"  # 한국쉘석유(002960). 연결 재무가 없다
Q1, Q2, Q3, Q4, FY = (
    FiscalPeriod.Q1,
    FiscalPeriod.Q2,
    FiscalPeriod.Q3,
    FiscalPeriod.Q4,
    FiscalPeriod.FY,
)

Respond = Callable[[httpx.Request], httpx.Response | None]


def _sample(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _status(code: str, message: str = "오류") -> dict[str, Any]:
    """표본이 없는 상태 응답. 코드만 어댑터 명세 6.1절을 따르고 설명은 지어낸 것이다."""
    return {"status": code, "message": message}


def _corp_zip(xml: bytes | None = None) -> bytes:
    """표본 XML을 실제 응답처럼 zip으로 싼다."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("CORPCODE.xml", xml or (FIXTURES / "CORPCODE.xml").read_bytes())
    return buffer.getvalue()


def _fixture_name(request: httpx.Request) -> str:
    """요청에 맞는 표본 파일 이름(확장자 제외)."""
    query = request.url.params
    endpoint = request.url.path.rsplit("/", 1)[-1].removesuffix(".json")
    if endpoint == "list":
        return f"list_{query['corp_code']}_p{query['page_no']}"
    name = f"{endpoint}_{query['corp_code']}_{query['bsns_year']}_{query['reprt_code']}"
    return f"{name}_{query['fs_div']}" if endpoint == "fnlttSinglAcntAll" else name


class FakeDart:
    """가짜 OpenDART. `respond`가 응답을 주지 않으면 표본을, 표본도 없으면 `013`을 준다."""

    def __init__(self, respond: Respond | None = None, tmp_path: Path | None = None) -> None:
        self.respond = respond
        self.cache_path = (tmp_path or Path("unused")) / "cache" / "dart_corp_codes.json"
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.now = NOW

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET" and request.url.host == "opendart.fss.or.kr"
        response = self.respond(request) if self.respond else None
        if response is not None:
            return response
        if request.url.path.endswith("/corpCode.xml"):
            return httpx.Response(200, content=_corp_zip())
        path = FIXTURES / f"{_fixture_name(request)}.json"
        if not path.exists():
            return httpx.Response(200, json=_sample("error_013"))
        return httpx.Response(200, content=path.read_bytes())

    def adapter(self, api_key: str | None = API_KEY) -> DartAdapter:
        config = Config(_env_file=None, db_path="unused.db", dart_api_key=api_key)
        return DartAdapter(
            config,
            transport=httpx.MockTransport(self),
            sleep=self.sleeps.append,
            now=lambda: self.now,
            cache_path=self.cache_path,
        )

    def queries(self, endpoint: str | None = None) -> list[dict[str, str]]:
        """받은 요청의 인자. `endpoint`를 주면 그 API의 요청만 본다."""
        return [
            dict(request.url.params)
            for request in self.requests
            if endpoint is None or request.url.path.endswith(f"/{endpoint}")
        ]


def _always(payload: dict[str, Any], status: int = 200) -> Respond:
    return lambda _request: httpx.Response(status, json=payload)


def _edited(edit: Callable[[httpx.Request, dict[str, Any]], None]) -> Respond:
    """표본을 고쳐서 주는 응답 함수. 표본이 없는 요청은 그대로 둔다."""

    def respond(request: httpx.Request) -> httpx.Response | None:
        if request.url.path.endswith("/corpCode.xml"):
            return None
        path = FIXTURES / f"{_fixture_name(request)}.json"
        if not path.exists():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        edit(request, payload)
        return httpx.Response(200, json=payload)

    return respond


def _is_stock(request: httpx.Request) -> bool:
    return request.url.path.endswith("/stockTotqySttus.json")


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


# --- 계약 테스트: 공시와 재무 ---


@dataclass(frozen=True)
class Target:
    """계약 테스트를 적용할 대상 하나."""

    item_type: type
    key: contract.Key
    fetch: Callable[[DartAdapter], list[Any]]
    count: int  # 표본 전체를 받았을 때의 건수
    required: str  # 빼면 `FormatChangedError`가 나야 하는 항목
    row_filter: Callable[[dict[str, Any]], bool]  # `required`를 뺄 행


TARGETS = {
    "disclosures": Target(
        Disclosure,
        contract.by_filing,
        lambda adapter: adapter.disclosures(SAMSUNG, SINCE),
        10,
        "rcept_no",
        lambda row: "rcept_no" in row,
    ),
    # 삼성전자 2025년(17건)과 2026년 3분기까지(13건)
    "financials": Target(
        FinancialItem,
        contract.by_period,
        lambda adapter: adapter.financials(SAMSUNG, 2025),
        30,
        "thstrm_amount",
        lambda row: row.get("account_id") == "ifrs-full_Revenue",
    ),
}


@pytest.fixture(params=list(TARGETS))
def target(request: pytest.FixtureRequest) -> Target:
    return TARGETS[request.param]


def _call(server: FakeDart, target: Target) -> contract.Call:
    adapter = server.adapter()
    return lambda: target.fetch(adapter)


def test_contract_normal_and_paged(target: Target) -> None:
    # 공시는 두 쪽, 재무는 보고서마다 나눠 온다. 정상 응답이 곧 여러 번 나눠 오는 응답이다
    server = FakeDart()
    contract.check_paged(
        _call(server, target),
        target.item_type,
        target.count,
        lambda: len(server.requests),
        target.key,
    )
    assert all(query["crtfc_key"] == API_KEY for query in server.queries())


def test_contract_normal_single_page() -> None:
    def one_page(_request: httpx.Request, payload: dict[str, Any]) -> None:
        payload |= {"total_count": 6, "total_page": 1}

    server = FakeDart(_edited(one_page))
    target = TARGETS["disclosures"]
    contract.check_normal(_call(server, target), Disclosure, 6, target.key)
    assert len(server.requests) == 1


def test_contract_missing_field(target: Target) -> None:
    def drop(_request: httpx.Request, payload: dict[str, Any]) -> None:
        for row in payload.get("list", []):
            if target.row_filter(row):
                row.pop(target.required)
                return

    error = contract.check_missing_field(_call(FakeDart(_edited(drop)), target))
    assert target.required in error.cause and error.adapter == "dart"
    assert error.raw_response


@pytest.mark.parametrize("code", ["020", "800"])
def test_contract_temporary(target: Target, code: str) -> None:
    server = FakeDart(_always(_status(code, "한도 초과")))
    error = contract.check_temporary(_call(server, target), lambda: len(server.requests))
    # 호출 간격(0.3초)을 맞추느라 쉰 것은 빼고 재시도 사이에 쉰 시간만 본다
    assert [seconds for seconds in server.sleeps if seconds >= 1] == list(RETRY_DELAYS)
    assert code in (error.raw_response or "")


def test_contract_temporary_server_error(target: Target) -> None:
    server = FakeDart(lambda _request: httpx.Response(503, text="점검 중"))
    contract.check_temporary(_call(server, target), lambda: len(server.requests))


@pytest.mark.parametrize("code", ["010", "011", "012", "901"])
def test_contract_auth(target: Target, code: str) -> None:
    payload = _sample("error_010") | {"status": code}
    server = FakeDart(_always(payload))
    error = contract.check_auth(_call(server, target))
    assert code in error.cause and len(server.requests) == 1  # 재시도하지 않는다


def test_contract_empty(target: Target) -> None:
    contract.check_empty(_call(FakeDart(_always(_sample("error_013"))), target))


def test_unknown_status_is_format_changed(target: Target) -> None:
    # 원본(list_all_4months_p1)에서 본 인자 오류
    payload = _status("100", "corp_code가 없는 경우 검색기간은 3개월만 가능합니다.")
    error = contract.check_missing_field(_call(FakeDart(_always(payload)), target))
    assert "status=100" in error.cause


def test_non_json_response_is_format_changed(target: Target) -> None:
    server = FakeDart(lambda _request: httpx.Response(200, text="<html>오류</html>"))
    error = contract.check_missing_field(_call(server, target))
    assert "status" in error.cause


def test_missing_list_is_format_changed(target: Target) -> None:
    def drop(_request: httpx.Request, payload: dict[str, Any]) -> None:
        payload.pop("list", None)

    error = contract.check_missing_field(_call(FakeDart(_edited(drop)), target))
    assert "list" in error.cause


def test_missing_key_raises_auth_without_calling(target: Target) -> None:
    server = FakeDart()
    adapter = server.adapter(api_key=None)
    assert adapter.available() is False
    with pytest.raises(AuthError):
        target.fetch(adapter)
    assert server.requests == []


def test_available_with_key() -> None:
    assert FakeDart().adapter().available() is True
    assert FakeDart().adapter().name == "dart"


# --- 비밀값 ---


def test_api_key_is_masked_in_errors_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if len(server.requests) <= 1:
            # httpx의 오류 문구에 주소가 섞이는 경우
            raise httpx.ConnectError(f"{request.url} 연결 실패", request=request)
        return httpx.Response(200, json=_status("100", f"잘못된 요청: {request.url}"))

    server = FakeDart(respond)
    with caplog.at_level(logging.DEBUG), pytest.raises(FormatChangedError) as info:
        server.adapter().disclosures(SAMSUNG, SINCE)
    error = info.value
    assert API_KEY in str(server.requests[0].url)  # 인증키는 주소로 간다
    for text in (str(error), error.cause, error.raw_response or "", caplog.text):
        assert API_KEY not in text
    assert MASK in error.cause and MASK in (error.raw_response or "")
    # 재시도 로그에는 원인이 남되 주소의 인증키는 가려진다
    assert "연결 실패" in caplog.text and MASK in caplog.text


def test_api_key_is_masked_after_retries() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"{request.url} 연결 실패", request=request)

    with pytest.raises(TemporaryError) as info:
        FakeDart(respond).adapter().financials(SAMSUNG, 2025)
    assert API_KEY not in str(info.value) and MASK in info.value.cause


# --- 공시 ---


def test_disclosures_converts_rows() -> None:
    server = FakeDart()
    items = server.adapter().disclosures(SAMSUNG, SINCE)
    by_id = {item.source_id: item for item in items}
    assert by_id["20261218000460"] == Disclosure(
        source_id="20261218000460",
        title="주식등의대량보유상황보고서(일반)",
        form_type=None,
        filed_at=dt.datetime(2026, 12, 18, 0, 0, tzinfo=KST),
        url="https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20261218000460",
    )
    # 제목 뒤에 붙어 오는 공백을 뗀다
    assert by_id["20261209800598"].title == "최대주주등소유주식변동신고서"
    assert all(item.title == item.title.strip() for item in items)
    # 시각은 UTC로 돌려준다(한국 0시 = 전날 15시)
    assert all(item.filed_at.utcoffset() == dt.timedelta(0) for item in items)
    assert by_id["20261218000460"].filed_at.hour == 15


def test_disclosures_requests_since_date_to_today_in_kst() -> None:
    server = FakeDart()
    server.adapter().disclosures(SAMSUNG, SINCE)
    queries = server.queries("list.json")
    assert [query["page_no"] for query in queries] == ["1", "2"]
    for query in queries:
        assert query["corp_code"] == SAMSUNG
        assert (query["bgn_de"], query["end_de"]) == ("20261202", "20261226")
        assert query["page_count"] == "100"


def test_disclosures_dedupes_repeated_rows() -> None:
    # 두 쪽에 같은 공시가 겹쳐 와도 접수번호로 하나만 남긴다
    def repeat(request: httpx.Request, payload: dict[str, Any]) -> None:
        if request.url.params["page_no"] == "2":
            payload["list"] = _sample("list_00126380_p1")["list"]

    items = FakeDart(_edited(repeat)).adapter().disclosures(SAMSUNG, SINCE)
    assert len(items) == 6


def test_disclosures_future_since_returns_empty_without_calling() -> None:
    server = FakeDart()
    assert server.adapter().disclosures(SAMSUNG, NOW + dt.timedelta(days=2)) == []
    assert server.requests == []


def test_disclosures_rejects_naive_since() -> None:
    with pytest.raises(ValueError, match="시간대"):
        FakeDart().adapter().disclosures(SAMSUNG, dt.datetime(2026, 12, 1))


def test_disclosures_bad_date_is_format_changed() -> None:
    def spoil(_request: httpx.Request, payload: dict[str, Any]) -> None:
        payload["list"][0]["rcept_dt"] = "2026-12-18"

    with pytest.raises(FormatChangedError, match="rcept_dt"):
        FakeDart(_edited(spoil)).adapter().disclosures(SAMSUNG, SINCE)


# --- 재무 ---


def test_financials_fourth_quarter_is_annual_minus_nine_months() -> None:
    items = FakeDart().adapter().financials(SAMSUNG, 2025)
    revenue = [_value(items, 2025, period, Account.REVENUE) for period in (Q1, Q2, Q3, Q4)]
    assert revenue == [
        79_140_503_000_000,
        74_566_317_000_000,
        86_061_747_000_000,
        93_837_371_000_000,  # 333,605,938 − 239,768,567(백만원)
    ]
    assert sum(revenue) == 333_605_938_000_000
    assert _value(items, 2025, Q4, Account.OPERATING_INCOME) == 20_073_660_000_000
    # 순이익과 자본은 지배주주분이다
    assert _value(items, 2025, Q4, Account.NET_INCOME) == 44_260_956_000_000 - 24_968_902_000_000
    assert _value(items, 2025, Q4, Account.EQUITY) == 424_313_255_000_000
    # 4분기를 만든 해에는 연간 값을 따로 돌려주지 않는다
    assert not [item for item in items if item.fiscal_period == FY]
    assert {item.currency for item in items} == {"KRW"}


def test_financials_period_end_from_stock_report_or_calendar() -> None:
    items = FakeDart().adapter().financials(SAMSUNG, 2025)
    ends = {(item.fiscal_year, item.fiscal_period): item.period_end for item in items}
    assert ends == {
        (2025, Q1): dt.date(2025, 3, 31),
        (2025, Q2): dt.date(2025, 6, 30),  # 주식 총수 표본이 없어(013) 달력으로 계산한 값
        (2025, Q3): dt.date(2025, 9, 30),
        (2025, Q4): dt.date(2025, 12, 31),
        (2026, Q1): dt.date(2026, 3, 31),
        (2026, Q2): dt.date(2026, 6, 30),
        (2026, Q3): dt.date(2026, 9, 30),
    }


def test_financials_period_end_follows_stlm_dt() -> None:
    # 12월 결산이 아닌 회사는 주식 총수 응답의 기말일을 따른다
    def shift(request: httpx.Request, payload: dict[str, Any]) -> None:
        if _is_stock(request):
            for row in payload["list"]:
                row["stlm_dt"] = "2026-03-31"

    items = FakeDart(_edited(shift)).adapter().financials(SAMSUNG, 2025)
    revenue = _find(items, 2025, Q4, Account.REVENUE)
    assert revenue is not None and revenue.period_end == dt.date(2026, 3, 31)


def test_financials_shares_only_where_reported() -> None:
    items = FakeDart().adapter().financials(SAMSUNG, 2025)
    shares = {
        (item.fiscal_year, item.fiscal_period): item.value
        for item in items
        if item.account == Account.SHARES
    }
    # 2025년부터 1분기·3분기 보고서는 `합계` 행이 있어도 값이 `-`다
    assert shares == {(2025, Q4): 6_735_612_586, (2026, Q2): 6_648_649_811}


@pytest.mark.parametrize(
    "name",
    [
        "stockTotqySttus_00126380_2021_11013",  # 보통주 구분이 `보통부`로 잘못 적힌 보고서
        "stockTotqySttus_00126380_2025_11011",
        "stockTotqySttus_00126380_2026_11012",
    ],
)
def test_stock_values_total_is_common_plus_preferred(name: str) -> None:
    rows = _sample(name)["list"]
    by_kind = {row["se"]: int(row["istc_totqy"].replace(",", "")) for row in rows[:3]}
    common = by_kind.get("보통주", by_kind.get("보통부"))
    assert common is not None and by_kind["우선주"] > 0
    shares, _ = dart._stock_values(rows)
    assert shares == by_kind["합계"] == common + by_kind["우선주"]


def test_stock_values_without_total_row_has_no_shares() -> None:
    # 종류별 행을 더해 만들지 않는다. `합계` 행이 없으면 주식 수 없음이다
    rows = [
        row for row in _sample("stockTotqySttus_00126380_2025_11011")["list"] if row["se"] != "합계"
    ]
    assert [row["se"] for row in rows] == ["보통주", "우선주", "비고"]
    assert dart._stock_values(rows) == (None, dt.date(2025, 12, 31))


def test_stock_values_dash_total_has_no_shares() -> None:
    rows = _sample("stockTotqySttus_00126380_2026_11013")["list"]
    assert [(row["se"], row["istc_totqy"]) for row in rows] == [("합계", "-"), ("비고", "-")]
    assert dart._stock_values(rows) == (None, dt.date(2026, 3, 31))


def test_financials_dash_shares_are_skipped() -> None:
    def dash(request: httpx.Request, payload: dict[str, Any]) -> None:
        if _is_stock(request):
            for row in payload["list"]:
                row["istc_totqy"] = "-"

    items = FakeDart(_edited(dash)).adapter().financials(SAMSUNG, 2025)
    assert not [item for item in items if item.account == Account.SHARES]
    assert len(items) == 28 and _value(items, 2025, Q4, Account.REVENUE) == 93_837_371_000_000


def test_stock_values_ignores_mislabeled_common_stock_row() -> None:
    # 2021년 1분기 표본은 보통주 구분이 `보통부`로 잘못 적혀 있다. `합계` 행은 정상이라 값이 나온다
    rows = _sample("stockTotqySttus_00126380_2021_11013")["list"]
    assert rows[0]["se"] == "보통부"
    assert dart._stock_values(rows) == (6_792_669_250, dt.date(2021, 3, 31))


def test_financials_current_year_returns_available_quarters_only() -> None:
    server = FakeDart()
    items = server.adapter().financials(SAMSUNG, 2026)
    assert {item.fiscal_period for item in items} == {Q1, Q2, Q3}
    assert _value(items, 2026, Q3, Account.REVENUE) == 195_253_209_000_000
    # 보고서 네 개를 모두 부르고, 없는 사업보고서의 주식 총수는 부르지 않는다
    statements = server.queries("fnlttSinglAcntAll.json")
    assert [query["reprt_code"] for query in statements] == ["11013", "11012", "11014", "11011"]
    assert len(server.queries("stockTotqySttus.json")) == 3


def test_financials_does_not_call_future_years() -> None:
    server = FakeDart()
    assert server.adapter().financials(SAMSUNG, 2027) == []
    assert server.requests == []
    server.adapter().financials(SAMSUNG, 2025)
    assert {query["bsns_year"] for query in server.queries()} == {"2025", "2026"}


def test_financials_financial_company_has_no_revenue() -> None:
    server = FakeDart()
    server.now = dt.datetime(2025, 12, 31, 3, 0, tzinfo=dt.UTC)
    items = server.adapter().financials(KB, 2025)
    assert not [item for item in items if item.account == Account.REVENUE]
    # 영업이익은 `ifrs-full_ProfitLossFromOperatingActivities`에서 읽는다
    operating = [
        _value(items, 2025, period, Account.OPERATING_INCOME) for period in (Q1, Q2, Q3, Q4)
    ]
    assert operating == [
        2_293_028_000_000,
        2_132_971_000_000,
        2_334_990_000_000,
        8_517_711_000_000 - 6_760_989_000_000,
    ]
    # 전체 순이익(1,699,122)이 아니라 지배주주분이다. 현금흐름표의 같은 ID도 고르지 않는다
    assert _value(items, 2025, Q1, Account.NET_INCOME) == 1_697_271_000_000
    assert _value(items, 2025, Q4, Account.EQUITY) == 59_048_211_000_000
    assert _value(items, 2025, Q4, Account.SHARES) == 381_462_103


def test_financials_old_prefix_and_annual_only() -> None:
    # 2018년 표본은 접두사가 `ifrs_`이고 사업보고서만 있다
    server = FakeDart()
    server.now = dt.datetime(2018, 12, 31, 3, 0, tzinfo=dt.UTC)
    items = server.adapter().financials(SAMSUNG, 2018)
    assert {(item.fiscal_period, item.account): item.value for item in items} == {
        # 3분기 누적이 없어 손익은 연간 값만 돌려준다
        (FY, Account.REVENUE): 243_771_415_000_000,
        (FY, Account.OPERATING_INCOME): 58_886_669_000_000,
        (FY, Account.NET_INCOME): 43_890_877_000_000,
        (Q4, Account.EQUITY): 240_068_993_000_000,
    }
    assert {item.period_end for item in items} == {dt.date(2018, 12, 31)}


def test_financials_without_cumulative_returns_annual_only_for_that_account() -> None:
    # 3분기 보고서에 매출의 누적 값만 비어 있으면 매출만 연간으로 돌려준다
    def blank(request: httpx.Request, payload: dict[str, Any]) -> None:
        if request.url.params.get("reprt_code") == "11014":
            for row in payload["list"]:
                if row.get("account_id") == "ifrs-full_Revenue":
                    row["thstrm_add_amount"] = ""

    items = FakeDart(_edited(blank)).adapter().financials(SAMSUNG, 2025)
    revenue = {
        item.fiscal_period: item.value
        for item in items
        if item.fiscal_year == 2025 and item.account == Account.REVENUE
    }
    assert revenue == {FY: 333_605_938_000_000}
    assert _value(items, 2025, Q4, Account.OPERATING_INCOME) == 20_073_660_000_000
    assert _value(items, 2025, Q1, Account.OPERATING_INCOME) == 6_685_272_000_000


def test_financials_switches_to_separate_statements() -> None:
    server = FakeDart()
    items = server.adapter().financials(SHELL, 2025)
    assert {(item.fiscal_period, item.account): item.value for item in items} == {
        (FY, Account.REVENUE): 344_959_163_929,
        (FY, Account.OPERATING_INCOME): 52_781_327_678,
        # 지배주주분 행이 없어 `ifrs-full_ProfitLoss`와 `ifrs-full_Equity`를 쓴다
        (FY, Account.NET_INCOME): 48_227_962_489,
        # 자본변동표(SCE)의 같은 ID(기초 132,223,733,508 등)가 아니라 재무상태표 값이다
        (Q4, Account.EQUITY): 140_361_831_154,
    }
    statements = server.queries("fnlttSinglAcntAll.json")
    used = [(query["bsns_year"], query["reprt_code"], query["fs_div"]) for query in statements]
    assert used == [
        # 자료가 처음 올 때까지는 연결과 별도를 차례로 부른다
        ("2025", "11013", "CFS"),
        ("2025", "11013", "OFS"),
        ("2025", "11012", "CFS"),
        ("2025", "11012", "OFS"),
        ("2025", "11014", "CFS"),
        ("2025", "11014", "OFS"),
        ("2025", "11011", "CFS"),
        ("2025", "11011", "OFS"),
        # 별도로 정해진 뒤에는 끝까지 별도만 부른다
        ("2026", "11013", "OFS"),
        ("2026", "11012", "OFS"),
        ("2026", "11014", "OFS"),
        ("2026", "11011", "OFS"),
    ]


def test_financials_keeps_consolidated_once_found() -> None:
    server = FakeDart()
    server.adapter().financials(SAMSUNG, 2025)
    statements = server.queries("fnlttSinglAcntAll.json")
    # 2026년 사업보고서가 없어도(013) 별도로 바꾸지 않는다
    assert {query["fs_div"] for query in statements} == {"CFS"}
    assert len(statements) == 8 and len(server.queries("stockTotqySttus.json")) == 7


def test_financials_prefers_income_statement_over_comprehensive() -> None:
    # 같은 ID가 IS와 CIS에 모두 있으면 IS의 값 하나만 쓴다
    def split(request: httpx.Request, payload: dict[str, Any]) -> None:
        if request.url.params.get("reprt_code") != "11013":
            return
        for row in payload.get("list", []):
            if (row.get("sj_div"), row.get("account_id")) == ("CIS", "ifrs-full_ProfitLoss"):
                row["account_id"] = "ifrs-full_ProfitLossAttributableToOwnersOfParent"
                row["thstrm_amount"] = "1"

    items = FakeDart(_edited(split)).adapter().financials(SAMSUNG, 2026)
    assert _value(items, 2026, Q1, Account.NET_INCOME) == 47_101_190_000_000


def test_financials_reads_commas_and_blank_amounts() -> None:
    def edit(request: httpx.Request, payload: dict[str, Any]) -> None:
        if request.url.params.get("reprt_code") != "11013":
            return
        for row in payload.get("list", []):
            if row.get("sj_div") != "IS":
                continue
            if row["account_id"] == "ifrs-full_Revenue":
                row["thstrm_amount"] = "133,873,444,000,000"
            elif row["account_id"] == "dart_OperatingIncomeLoss":
                row["thstrm_amount"] = "-"
            elif row["account_id"] == "ifrs-full_ProfitLossAttributableToOwnersOfParent":
                row["thstrm_amount"] = "-5,000"

    items = FakeDart(_edited(edit)).adapter().financials(SAMSUNG, 2026)
    assert _value(items, 2026, Q1, Account.REVENUE) == 133_873_444_000_000
    assert _find(items, 2026, Q1, Account.OPERATING_INCOME) is None  # 없는 값
    assert _value(items, 2026, Q1, Account.NET_INCOME) == -5_000  # 적자


def test_financials_non_numeric_amount_is_format_changed() -> None:
    def spoil(_request: httpx.Request, payload: dict[str, Any]) -> None:
        for row in payload.get("list", []):
            if row.get("account_id") == "ifrs-full_Revenue":
                row["thstrm_amount"] = "1.5억"

    with pytest.raises(FormatChangedError, match="thstrm_amount"):
        FakeDart(_edited(spoil)).adapter().financials(SAMSUNG, 2025)


def test_financials_rejects_other_report() -> None:
    # 틀린 보고서 코드에는 오류 없이 사업보고서가 온다. 요청과 다른 보고서는 받지 않는다
    annual = _sample("fnlttSinglAcntAll_00126380_2025_11011_CFS")
    with pytest.raises(FormatChangedError, match="다른 보고서"):
        FakeDart(_always(annual)).adapter().financials(SAMSUNG, 2025)


# --- 기업 조회 ---


def test_company_finds_listed_company_and_caches(tmp_path: Path) -> None:
    server = FakeDart(tmp_path=tmp_path)
    adapter = server.adapter()
    assert adapter.company(Market.KR, "005930") == Company(name="삼성전자", identifier=SAMSUNG)
    assert adapter.company(Market.KR, " 105560 ") == Company(name="KB금융", identifier=KB)
    assert adapter.company(Market.KR, "069500") is None  # ETF는 목록에 없다
    # 목록은 한 번만 받고 상장사만 저장한다
    assert len(server.requests) == 1 and server.requests[0].url.path.endswith("/corpCode.xml")
    saved = json.loads(server.cache_path.read_text(encoding="utf-8"))
    assert set(saved["companies"]) == {"005930", "105560", "002960"}
    assert API_KEY not in server.cache_path.read_text(encoding="utf-8")
    # 새로 만든 어댑터도 저장된 파일을 쓴다
    assert server.adapter().company(Market.KR, "002960") == Company(
        name="한국쉘석유", identifier=SHELL
    )
    assert len(server.requests) == 1


def test_company_refreshes_cache_after_seven_days(tmp_path: Path) -> None:
    server = FakeDart(tmp_path=tmp_path)
    adapter = server.adapter()
    adapter.company(Market.KR, "005930")
    server.now = NOW + dt.timedelta(days=7)
    adapter.company(Market.KR, "005930")
    assert len(server.requests) == 1  # 7일까지는 그대로 쓴다
    server.now = NOW + dt.timedelta(days=7, seconds=1)
    assert adapter.company(Market.KR, "005930") == Company(name="삼성전자", identifier=SAMSUNG)
    assert len(server.requests) == 2
    saved = json.loads(server.cache_path.read_text(encoding="utf-8"))
    assert dt.datetime.fromisoformat(saved["fetched_at"]) == server.now


def test_company_refetches_broken_cache(tmp_path: Path) -> None:
    server = FakeDart(tmp_path=tmp_path)
    server.cache_path.parent.mkdir(parents=True)
    server.cache_path.write_text("{깨진 파일", encoding="utf-8")
    assert server.adapter().company(Market.KR, "005930") is not None
    assert len(server.requests) == 1
    assert "005930" in json.loads(server.cache_path.read_text(encoding="utf-8"))["companies"]


def test_company_rejects_other_market(tmp_path: Path) -> None:
    server = FakeDart(tmp_path=tmp_path)
    with pytest.raises(NotSupportedError):
        server.adapter().company(Market.US, "AAPL")
    assert server.requests == []


def test_company_without_key_raises_auth(tmp_path: Path) -> None:
    server = FakeDart(tmp_path=tmp_path)
    with pytest.raises(AuthError):
        server.adapter(api_key=None).company(Market.KR, "005930")
    assert server.requests == [] and not server.cache_path.exists()


@pytest.mark.parametrize(
    ("body", "error_type"),
    [
        # 기업 목록의 오류는 XML로 온다고 문서에 적혀 있다(표본 없음). JSON으로 와도 같게 가린다
        (b"<result><status>010</status><message>x</message></result>", AuthError),
        (json.dumps(_status("901")).encode(), AuthError),
        (b"<result><status>100</status><message>x</message></result>", FormatChangedError),
        (b"PK-not-a-zip", FormatChangedError),
        (_corp_zip(b"<result><list><corp_code>1</corp_code>"), FormatChangedError),
        (_corp_zip(b"<result></result>"), FormatChangedError),  # 상장사가 없다
    ],
)
def test_company_failures_do_not_write_cache(
    tmp_path: Path, body: bytes, error_type: type[AdapterError]
) -> None:
    server = FakeDart(lambda _request: httpx.Response(200, content=body), tmp_path)
    with pytest.raises(error_type):
        server.adapter().company(Market.KR, "005930")
    assert not server.cache_path.exists()


def test_company_temporary_status_is_retried(tmp_path: Path) -> None:
    body = "<result><status>020</status><message>한도 초과</message></result>"
    server = FakeDart(lambda _request: httpx.Response(200, text=body), tmp_path)
    adapter = server.adapter()
    contract.check_temporary(
        lambda: [adapter.company(Market.KR, "005930")], lambda: len(server.requests)
    )


# --- 점검 ---


def test_check_calls_list_once_for_last_seven_days() -> None:
    server = FakeDart()
    server.adapter().check()
    assert len(server.requests) == 1
    query = server.queries("list.json")[0]
    assert query["corp_code"] == SAMSUNG and query["page_no"] == "1"
    assert (query["bgn_de"], query["end_de"]) == ("20261219", "20261226")


def test_check_passes_when_no_disclosure_in_week() -> None:
    FakeDart(_always(_sample("error_013"))).adapter().check()


def test_check_raises_on_auth_and_format() -> None:
    with pytest.raises(AuthError):
        FakeDart(_always(_sample("error_010"))).adapter().check()
    broken = copy.deepcopy(_sample("list_00126380_p1"))
    broken["list"][0].pop("report_nm")
    with pytest.raises(FormatChangedError, match="report_nm"):
        FakeDart(_always(broken)).adapter().check()


# --- QA 보완: 경계와 드문 응답 ---


def _missing(*reports: tuple[str, str]) -> Respond:
    """`(연도, 보고서 코드)`의 재무제표를 없는 보고서(`013`)로 돌려주는 응답 함수."""

    def respond(request: httpx.Request) -> httpx.Response | None:
        query = request.url.params
        if (query.get("bsns_year"), query.get("reprt_code")) in reports:
            return httpx.Response(200, json=_sample("error_013"))
        return None

    return respond


def _periods(items: list[FinancialItem], year: int, account: Account) -> dict[FiscalPeriod, int]:
    return {
        item.fiscal_period: item.value
        for item in items
        if item.fiscal_year == year and item.account == account
    }


def test_disclosures_full_single_page_calls_once() -> None:
    # 한 쪽이 꽉 찼어도(100건) 전체 쪽 수가 1이면 다음 쪽을 부르지 않는다
    page = _sample("list_00126380_p1")
    page["list"] = [
        page["list"][0] | {"rcept_no": f"20261218{number:06d}"} for number in range(dart.PAGE_SIZE)
    ]
    page |= {"total_count": dart.PAGE_SIZE, "total_page": 1}
    server = FakeDart(_always(page))
    assert len(server.adapter().disclosures(SAMSUNG, SINCE)) == dart.PAGE_SIZE
    assert len(server.requests) == 1


def test_financials_settles_on_consolidated_after_empty_years() -> None:
    # 2024년은 연결·별도 모두 없다(013). 구분을 정하지 않고 있다가 2025년의 연결로 굳힌다
    server = FakeDart()
    items = server.adapter().financials(SAMSUNG, 2024)
    assert len(items) == TARGETS["financials"].count
    statements = server.queries("fnlttSinglAcntAll.json")
    by_year = {
        year: [query["fs_div"] for query in statements if query["bsns_year"] == year]
        for year in ("2024", "2025", "2026")
    }
    assert by_year == {"2024": ["CFS", "OFS"] * 4, "2025": ["CFS"] * 4, "2026": ["CFS"] * 4}
    # 재무제표가 없는 보고서의 주식 총수는 부르지 않는다
    assert not [q for q in server.queries("stockTotqySttus.json") if q["bsns_year"] == "2024"]


def test_financials_without_third_report_returns_annual_only() -> None:
    # 1·2분기와 사업보고서는 있고 3분기 보고서가 없는 해: 손익은 연간 값만 돌려준다
    items = FakeDart(_missing(("2025", "11014"))).adapter().financials(SAMSUNG, 2025)
    for account, annual in (
        (Account.REVENUE, 333_605_938_000_000),
        (Account.OPERATING_INCOME, 43_601_051_000_000),
        (Account.NET_INCOME, 44_260_956_000_000),
    ):
        assert _periods(items, 2025, account) == {FY: annual}
    # 잔액은 보고서마다 그대로 있다
    assert list(_periods(items, 2025, Account.EQUITY)) == [Q1, Q2, Q4]
    assert list(_periods(items, 2026, Account.REVENUE)) == [Q1, Q2, Q3]


def test_financials_without_third_and_annual_reports_returns_reported_quarters() -> None:
    # 사업보고서도 없으면 연간 값이 없다. 진행 중인 해처럼 보고된 분기만 돌려준다
    respond = _missing(("2025", "11014"), ("2025", "11011"))
    items = FakeDart(respond).adapter().financials(SAMSUNG, 2025)
    assert _periods(items, 2025, Account.REVENUE) == {
        Q1: 79_140_503_000_000,
        Q2: 74_566_317_000_000,
    }
    assert {item.fiscal_period for item in items if item.fiscal_year == 2025} == {Q1, Q2}


def _blank_revenue(*fields: tuple[str, str]) -> Respond:
    """`(보고서 코드, 항목)`마다 그 보고서의 매출 행에서 항목을 비운다."""

    def blank(request: httpx.Request, payload: dict[str, Any]) -> None:
        for code, field in fields:
            if request.url.params.get("reprt_code") != code:
                continue
            for row in payload.get("list", []):
                if row.get("account_id") == "ifrs-full_Revenue":
                    row[field] = ""

    return _edited(blank)


def test_financials_blank_third_quarter_amount_uses_cumulative() -> None:
    # 3분기 보고서의 3개월 값이 비어도 누적 값으로 4분기를 만들고, 3분기는 누적의 차로 구한다
    respond = _blank_revenue(("11014", "thstrm_amount"))
    items = FakeDart(respond).adapter().financials(SAMSUNG, 2025)
    assert _periods(items, 2025, Account.REVENUE) == {
        Q1: 79_140_503_000_000,
        Q2: 74_566_317_000_000,
        Q3: 239_768_567_000_000 - 153_706_820_000_000,
        Q4: 93_837_371_000_000,
    }
    assert _value(items, 2025, Q3, Account.REVENUE) == 86_061_747_000_000
    third = _find(items, 2025, Q3, Account.REVENUE)
    assert third is not None and third.period_end == dt.date(2025, 9, 30)
    # 진행 중인 해(사업보고서 없음)도 같은 방법으로 3분기를 구한다
    assert _value(items, 2026, Q3, Account.REVENUE) == 195_253_209_000_000


def test_financials_blank_third_quarter_without_half_cumulative_returns_annual_only() -> None:
    # 반기 누적도 비어 3분기를 구할 수 없으면 그 항목은 연간 값만 돌려준다
    respond = _blank_revenue(("11014", "thstrm_amount"), ("11012", "thstrm_add_amount"))
    items = FakeDart(respond).adapter().financials(SAMSUNG, 2025)
    assert _periods(items, 2025, Account.REVENUE) == {FY: 333_605_938_000_000}
    assert list(_periods(items, 2025, Account.OPERATING_INCOME)) == [Q1, Q2, Q3, Q4]
    # 사업보고서가 없는 해는 구할 수 없는 3분기만 빠진다
    assert list(_periods(items, 2026, Account.REVENUE)) == [Q1, Q2]


def test_financials_ignores_blank_keys_of_unused_rows() -> None:
    # 쓰지 않는 행의 빈 값 때문에 전체가 실패하지 않는다
    def add_blank_rows(request: httpx.Request, payload: dict[str, Any]) -> None:
        if not _is_stock(request) and "list" in payload:
            payload["list"].insert(0, {**payload["list"][0], "sj_div": "", "account_id": None})
            payload["list"].append({**payload["list"][0], "account_id": " "})

    server = FakeDart(_edited(add_blank_rows))
    target = TARGETS["financials"]
    assert server.adapter().financials(SAMSUNG, 2025) == target.fetch(FakeDart().adapter())


@pytest.mark.parametrize("field", ["sj_div", "account_id"])
def test_financials_row_without_statement_keys_is_format_changed(field: str) -> None:
    def drop(request: httpx.Request, payload: dict[str, Any]) -> None:
        if not _is_stock(request) and "list" in payload:
            payload["list"][-1].pop(field)

    with pytest.raises(FormatChangedError, match=field):
        FakeDart(_edited(drop)).adapter().financials(SAMSUNG, 2025)


def test_api_key_with_special_characters_is_masked_in_every_encoding() -> None:
    api_key = "KEY with+odd/chars&=%~*"

    def respond(request: httpx.Request) -> httpx.Response:
        sent = request.url.query.decode()  # httpx가 실제로 보낸 모양(공백이 `+`)
        echoed = f"{sent} | {quote(api_key, safe='')} | {quote_plus(api_key)} | {api_key}"
        return httpx.Response(200, json=_status("100", echoed))

    server = FakeDart(respond)
    with pytest.raises(FormatChangedError) as info:
        server.adapter(api_key=api_key).disclosures(SAMSUNG, SINCE)
    error = info.value
    assert "KEY+with%2Bodd" in server.requests[0].url.query.decode()
    for text in (str(error), error.cause, error.raw_response or ""):
        for part in ("KEY", "odd", "chars"):
            assert part not in text
    assert error.cause.count(MASK) == 4


@pytest.mark.parametrize(
    "companies",
    [
        {"005930": "삼성전자"},  # 값이 객체가 아니다
        {"005930": {"name": "삼성전자"}},  # 고유번호가 없다
        {"005930": {"corp_code": SAMSUNG, "name": None}},
        {"005930": {"corp_code": "", "name": "삼성전자"}},
        {},
        ["005930"],
    ],
)
def test_company_refetches_cache_of_other_shape(
    tmp_path: Path, companies: Any, caplog: pytest.LogCaptureFixture
) -> None:
    server = FakeDart(tmp_path=tmp_path)
    server.cache_path.parent.mkdir(parents=True)
    saved = {"fetched_at": NOW.isoformat(), "companies": companies}
    server.cache_path.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
    adapter = server.adapter()
    with caplog.at_level(logging.WARNING):
        found = adapter.company(Market.KR, "005930")
    assert found == Company(name="삼성전자", identifier=SAMSUNG)
    assert "다시 받습니다" in caplog.text
    # 다시 받은 목록으로 바꿔 놓아 다음 조회는 파일을 쓴다
    assert adapter.company(Market.KR, "105560") == Company(name="KB금융", identifier=KB)
    assert len(server.requests) == 1
