"""SEC EDGAR 어댑터(공시, 재무, 기업 조회). 어댑터 명세(DG01) 6.1절의 확인 결과를 따른다."""

import datetime as dt
import itertools
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from alpha_desk.adapters import cache
from alpha_desk.adapters.http import HttpCaller
from alpha_desk.config import Config
from alpha_desk.domain import (
    Account,
    AuthError,
    Company,
    Disclosure,
    FinancialItem,
    FiscalPeriod,
    FormatChangedError,
    Market,
    NotSupportedError,
)

logger = logging.getLogger(__name__)

DATA_HOST = "https://data.sec.gov"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"  # 기업 목록만 호스트가 다르다
SUBMISSIONS_PATH = "/submissions/CIK{cik}.json"
FACTS_PATH = "/api/xbrl/companyfacts/CIK{cik}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{folder}/{document}"

MIN_INTERVAL = 0.2  # 호출 간격(초). 두 호스트에 함께 적용한다
CIK_DIGITS = 10
CHECK_CIK = "0000320193"  # `AAPL`
CACHE_PATH = Path("data/cache/edgar_tickers.json")
CURRENCY = "USD"
SHARES_UNIT = "shares"
SHARES_MAX_DELAY = dt.timedelta(days=60)  # 주식 수의 기준일은 기말일보다 0~6주 늦다

# 값을 읽는 보고서(정정본 `/A`, 결산기 변경 `10-KT` 포함). 주주총회 소집 서류(`DEF 14A`)에도
# 연간 순이익이 실리는데 반올림한 값이라, 제출이 늦다는 이유로 고르면 4분기 값이 틀어진다
REPORT_FORMS = ("10-K", "10-Q")
QUARTER_DAYS = (80, 100)
ANNUAL_DAYS = (350, 380)
QUARTER_LENGTH = 91.25  # 분기 번호를 셀 때 쓰는 한 분기의 길이(일)
# 52·53주 결산은 기말이 1월 초로 넘어가는 해가 있다(2022-01-03~2023-01-01은 2022 회계연도)
YEAR_END_SLACK = dt.timedelta(days=7)
VALUE_LIMIT = 2**63  # DB의 정수 범위

# 공시 목록(`filings.recent`)에서 읽는 열. 열마다 같은 길이의 배열이다
_FILING_COLUMNS = (
    "accessionNumber",
    "form",
    "acceptanceDateTime",
    "primaryDocument",
    "primaryDocDescription",
)
_ACCESSION = re.compile(r"\d{10}-\d{2}-\d{6}")
# 5% 이상 주주의 지분 보고(정정본 `/A` 포함). `SC`로 시작하는 것은 2024년까지의 옛 표기다
HOLDING_FORMS = ("SCHEDULE 13D", "SCHEDULE 13G", "SC 13D", "SC 13G")
AMENDMENT_SUFFIX = "/A"
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

# 손익 항목마다 찾을 태그(앞에서부터). 매출 태그는 회사와 시기마다 달라 기간별로 합친다
_INCOME_TAGS: dict[Account, tuple[str, ...]] = {
    Account.REVENUE: (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
        "RevenuesNetOfInterestExpense",
    ),
    Account.OPERATING_INCOME: ("OperatingIncomeLoss",),
    Account.NET_INCOME: ("NetIncomeLoss",),
}
_EQUITY_TAG = "StockholdersEquity"
_SHARES_TAG = "EntityCommonStockSharesOutstanding"
_QUARTERS = (FiscalPeriod.Q1, FiscalPeriod.Q2, FiscalPeriod.Q3, FiscalPeriod.Q4)

type _Span = tuple[dt.date, dt.date]  # 기간의 (시작일, 종료일)
type _Slot = tuple[int, FiscalPeriod]  # (회계연도, 분기)


class _Malformed(ValueError):
    """형식이 다른 응답 조각. `source`는 오류에 원본으로 담을 부분이다."""

    def __init__(self, cause: str, source: object) -> None:
        super().__init__(cause)
        self.source = source


def _is_blocked(response: httpx.Response) -> bool:
    """한도를 넘기면 SEC는 403으로 잠시 막는다. 공용 호출부가 재시도하게 알려 준다."""
    return response.status_code == 403


# --- 값 변환. 항목이 없거나 형식이 다르면 `_Malformed`를 낸다 ---


def _date(row: dict[str, Any], field: str) -> dt.date:
    value = row.get(field)
    if not isinstance(value, str):
        raise _Malformed(f"{field} 항목이 없습니다", row)
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise _Malformed(f"{field} 값이 날짜가 아닙니다: {value!r}", row) from exc


def _number(row: dict[str, Any]) -> int:
    value = row.get("val")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Malformed("val 항목이 없거나 숫자가 아닙니다", row)
    try:
        number = round(value)
    except (ValueError, OverflowError) as exc:  # NaN, Infinity
        raise _Malformed(f"val 값이 유한한 수가 아닙니다: {value!r}", row) from exc
    if abs(number) >= VALUE_LIMIT:
        raise _Malformed("val 값이 너무 큽니다", row)
    return number


def _unit_rows(facts: dict[str, Any], tag: str, unit: str) -> list[dict[str, Any]]:
    """태그 하나의 그 단위 값들 가운데 정기 보고서의 것. 태그나 단위가 없으면 빈 목록이다."""
    node = facts.get(tag)
    if node is None:
        return []
    units = node.get("units") if isinstance(node, dict) else None
    if not isinstance(units, dict):
        raise _Malformed(f"{tag}에 units가 없습니다", {tag: node})
    rows = units.get(unit, [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise _Malformed(f"{tag}의 {unit} 값이 객체 목록이 아닙니다", {tag: units})
    return [row for row in rows if _is_report(row)]


def _is_report(row: dict[str, Any]) -> bool:
    form = row.get("form")
    if not isinstance(form, str):
        raise _Malformed("form 항목이 없습니다", row)
    return form.startswith(REPORT_FORMS)


def _durations(facts: dict[str, Any], tag: str) -> dict[_Span, int]:
    """기간 값. 같은 기간이 여러 번 있으면(다음 보고서의 비교 수치) 가장 늦게 제출된 값이다."""
    latest: dict[_Span, tuple[dt.date, int]] = {}
    for row in _unit_rows(facts, tag, CURRENCY):
        if "start" not in row:
            continue  # 시점 값
        span = (_date(row, "start"), _date(row, "end"))
        filed, value = _date(row, "filed"), _number(row)
        if span not in latest or filed > latest[span][0]:
            latest[span] = (filed, value)
    return {span: value for span, (_, value) in latest.items()}


def _instants(facts: dict[str, Any], tag: str, unit: str) -> dict[dt.date, int]:
    """시점 값. 같은 날짜가 여러 번 있으면 가장 늦게 제출된 값이다."""
    latest: dict[dt.date, tuple[dt.date, int]] = {}
    for row in _unit_rows(facts, tag, unit):
        if "start" in row:
            continue
        day, filed, value = _date(row, "end"), _date(row, "filed"), _number(row)
        if day not in latest or filed > latest[day][0]:
            latest[day] = (filed, value)
    return {day: value for day, (_, value) in latest.items()}


def _merged(facts: dict[str, Any], tags: tuple[str, ...]) -> dict[_Span, int]:
    """여러 태그의 기간 값을 합친다. 같은 기간이 여러 태그에 있으면 앞선 태그의 값이다."""
    merged: dict[_Span, int] = {}
    for tag in tags:
        for span, value in _durations(facts, tag).items():
            merged.setdefault(span, value)
    return merged


def _days(span: _Span) -> int:
    return (span[1] - span[0]).days


def _is_quarter(span: _Span) -> bool:
    return QUARTER_DAYS[0] <= _days(span) <= QUARTER_DAYS[1]


def _is_annual(span: _Span) -> bool:
    return ANNUAL_DAYS[0] <= _days(span) <= ANNUAL_DAYS[1]


def _fiscal_year(year_end: dt.date) -> int:
    """연간 구간이 끝나는 날의 회계연도. 기말이 1월 1~7일이면 전년도다."""
    return (year_end - YEAR_END_SLACK).year


def _fiscal_years(values: dict[Account, dict[_Span, int]]) -> list[_Span]:
    """회사의 연간 구간(끝나는 날 순). 앞 구간과 겹치는 구간은 버린다."""
    spans = {span for by_span in values.values() for span in by_span if _is_annual(span)}
    years: list[_Span] = []
    for span in sorted(spans, key=lambda span: (span[1], span[0])):
        if not years or span[0] > years[-1][1]:
            years.append(span)
    for before, after in itertools.pairwise(years):
        if _fiscal_year(before[1]) == _fiscal_year(after[1]):
            # 한 회계연도에 값이 둘이면 뒤의 것이 조용히 사라진다
            raise _Malformed(
                f"회계연도 {_fiscal_year(after[1])}에 연간 구간이 둘입니다",
                [[day.isoformat() for day in span] for span in (before, after)],
            )
    return years


def _quarter_number(start: dt.date, end: dt.date) -> int:
    """`start`부터 세어 `end`에 끝나는 분기가 몇 번째인지(1부터)."""
    return round((end - start).days / QUARTER_LENGTH)


def _account_slots(
    by_span: dict[_Span, int], years: list[_Span]
) -> dict[_Slot, tuple[dt.date, int]]:
    """손익 항목 하나의 `{(회계연도, 분기): (기말일, 값)}`.

    회계연도는 그 분기가 속한 연간 구간의 것(`_fiscal_year`), 분기 번호는 구간 안의 위치다.
    연간 값이 아직 없는 해의 분기는 직전 연간 구간의 끝에서 이어 센다.
    """
    slots: dict[_Slot, tuple[dt.date, int]] = {}
    inside: dict[_Span, list[tuple[int, dt.date, int]]] = {year: [] for year in years}
    for span in sorted(by_span, key=lambda span: (span[1], span[0])):
        if not _is_quarter(span):
            continue
        start, end = span
        year = next((year for year in years if year[0] <= start and end <= year[1]), None)
        if year is not None:
            inside[year].append((_quarter_number(year[0], end), end, by_span[span]))
            continue
        previous = [year for year in years if year[1] < start]
        if not previous:
            continue  # 첫 연간 구간보다 앞선 분기는 회계연도를 알 수 없다
        number = _quarter_number(previous[-1][1], end)
        if number < 1:
            continue
        fiscal_year = _fiscal_year(previous[-1][1]) + 1 + (number - 1) // 4
        slot = (fiscal_year, _QUARTERS[(number - 1) % 4])
        slots.setdefault(slot, (end, by_span[span]))

    for year, quarters in inside.items():
        fiscal_year, annual = _fiscal_year(year[1]), by_span.get(year)
        numbers = sorted(number for number, _, _ in quarters)
        if annual is not None and numbers not in ([1, 2, 3], [1, 2, 3, 4]):
            # 4분기를 만들 수 없다. 이 항목은 연간 값만 돌려준다
            slots.setdefault((fiscal_year, FiscalPeriod.FY), (year[1], annual))
            continue
        if len(set(numbers)) != len(numbers) or not all(1 <= n <= 4 for n in numbers):
            continue  # 연간 값도 없고 분기 번호도 정할 수 없다
        for number, end, value in quarters:
            slots.setdefault((fiscal_year, _QUARTERS[number - 1]), (end, value))
        if annual is not None and numbers == [1, 2, 3]:
            fourth = annual - sum(value for _, _, value in quarters)
            slots.setdefault((fiscal_year, FiscalPeriod.Q4), (year[1], fourth))
    return slots


def _financial_items(facts: dict[str, Any], start_year: int) -> list[FinancialItem]:
    """`companyfacts`의 `facts`를 분기 재무로 바꾼다. `us-gaap`이 없으면 빈 목록이다."""
    gaap, dei = facts.get("us-gaap"), facts.get("dei", {})
    if gaap is None:
        return []  # 외국 기업(20-F)은 `ifrs-full`만 있다
    if not isinstance(gaap, dict) or not isinstance(dei, dict):
        raise _Malformed("us-gaap이나 dei가 객체가 아닙니다", list(facts))
    values = {account: _merged(gaap, tags) for account, tags in _INCOME_TAGS.items()}
    years = _fiscal_years(values)

    found: dict[tuple[int, FiscalPeriod, Account], tuple[dt.date, int]] = {}
    # 잔액 항목을 붙일 분기. 연간 구간의 끝은 손익이 연간 값뿐이어도 4분기다
    period_ends: dict[_Slot, dt.date] = {
        (_fiscal_year(year[1]), FiscalPeriod.Q4): year[1] for year in years
    }
    for account, by_span in values.items():
        for (fiscal_year, period), (end, value) in _account_slots(by_span, years).items():
            found[(fiscal_year, period, account)] = (end, value)
            if period != FiscalPeriod.FY:
                period_ends.setdefault((fiscal_year, period), end)

    equity = _instants(gaap, _EQUITY_TAG, CURRENCY)
    shares = sorted(_instants(dei, _SHARES_TAG, SHARES_UNIT).items())
    for (fiscal_year, period), end in period_ends.items():
        if end in equity:
            found[(fiscal_year, period, Account.EQUITY)] = (end, equity[end])
        # 표지의 주식 수는 기말일이 아니라 조금 뒤의 날짜로 적힌다. 가장 가까운 뒤의 값을 쓴다
        count = next((v for day, v in shares if end <= day <= end + SHARES_MAX_DELAY), None)
        if count is not None:
            found[(fiscal_year, period, Account.SHARES)] = (end, count)

    items = [
        FinancialItem(
            fiscal_year=fiscal_year,
            fiscal_period=period,
            period_end=end,
            account=account,
            value=value,
            currency=CURRENCY,  # 주식 수에는 통화가 없어 재무의 통화를 적는다
        )
        for (fiscal_year, period, account), (end, value) in found.items()
        if fiscal_year >= start_year
    ]
    return sorted(items, key=lambda item: (item.period_end, item.fiscal_period, item.account))


def _filing_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """`filings.recent`의 열 방향 배열을 행으로 바꾼다."""
    filings = payload.get("filings")
    recent = filings.get("recent") if isinstance(filings, dict) else None
    if not isinstance(recent, dict):
        raise _Malformed("응답에 filings.recent가 없습니다", list(payload))
    columns = [recent.get(name) for name in _FILING_COLUMNS]
    lengths = {len(column) if isinstance(column, list) else None for column in columns}
    if None in lengths or len(lengths) != 1:
        raise _Malformed(
            f"filings.recent의 열({', '.join(_FILING_COLUMNS)})이 없거나 길이가 다릅니다",
            list(recent),
        )
    return [dict(zip(_FILING_COLUMNS, row, strict=True)) for row in zip(*columns, strict=True)]


def _filed_at(row: dict[str, Any]) -> dt.datetime:
    value = row.get("acceptanceDateTime")
    try:
        if not isinstance(value, str):
            raise ValueError("문자열이 아닙니다")
        filed_at = dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise _Malformed(f"acceptanceDateTime 값이 시각이 아닙니다: {value!r}", row) from exc
    # 시간대 표기가 없어도 UTC다(어댑터 명세 6.1절)
    return (
        filed_at.replace(tzinfo=dt.UTC) if filed_at.tzinfo is None else filed_at.astimezone(dt.UTC)
    )


def _disclosure(row: dict[str, Any], cik: str) -> Disclosure:
    accession, form = row["accessionNumber"], row["form"]
    if not isinstance(accession, str) or not _ACCESSION.fullmatch(accession):
        raise _Malformed(f"accessionNumber 값이 접수번호가 아닙니다: {accession!r}", row)
    if not isinstance(form, str) or not form.strip():
        raise _Malformed("form 항목이 비어 있습니다", row)
    document, description = row["primaryDocument"], row["primaryDocDescription"]
    if not isinstance(document, str) or not isinstance(description, str):
        raise _Malformed("primaryDocument나 primaryDocDescription이 문자열이 아닙니다", row)
    return Disclosure(
        source_id=accession,
        title=description.strip() or form.strip(),
        form_type=form.strip(),
        filed_at=_filed_at(row),
        url=ARCHIVE_URL.format(
            cik=int(cik),  # 주소에는 앞의 0을 뗀 CIK가 들어간다
            folder=accession.replace("-", ""),
            # `xslF345X06/…`처럼 접두사가 붙은 문서는 사람이 읽는 화면이라 그대로 쓴다
            document=document.strip() or f"{accession}-index.htm",
        ),
    )


def _is_own_holding_report(item: Disclosure, cik: str) -> bool:
    """그 회사가 다른 회사의 지분에 대해 낸 보고인지. `cik`는 10자리로 채운 값이다.

    지분 보고는 보고한 쪽과 대상 회사 양쪽의 공시 목록에 실린다. 접수번호의 앞 10자리는 제출한
    쪽의 번호라서, 그 회사 자신의 CIK면 남의 지분을 보고한 것이고 그 회사 주가와는 무관하다
    (JPM은 1년 165건 중 150건). 제출 대행사 번호로 시작하는 건은 어느 쪽인지 알 수 없어 남긴다.
    다른 서식에는 쓰지 않는다. 회사가 직접 내는 `8-K`, `10-K`도 자기 CIK로 시작한다.
    """
    form = (item.form_type or "").removesuffix(AMENDMENT_SUFFIX)
    return form in HOLDING_FORMS and item.source_id.startswith(f"{cik}-")


def _companies(payload: Any) -> dict[str, dict[str, str]]:
    """기업 목록을 `{티커: CIK(10자리)와 이름}`으로 바꾼다."""
    if not isinstance(payload, dict) or not payload:
        raise _Malformed("기업 목록이 비어 있거나 객체가 아닙니다", payload)
    companies: dict[str, dict[str, str]] = {}
    for row in payload.values():
        if not isinstance(row, dict):
            raise _Malformed("행이 객체가 아닙니다", row)
        cik, ticker, title = row.get("cik_str"), row.get("ticker"), row.get("title")
        if isinstance(cik, bool) or not isinstance(cik, (int, str)) or not str(cik).isdigit():
            raise _Malformed("cik_str 항목이 없거나 숫자가 아닙니다", row)
        if not isinstance(ticker, str) or not ticker.strip():
            raise _Malformed("ticker 항목이 없거나 비어 있습니다", row)
        if not isinstance(title, str) or not title.strip():
            raise _Malformed("title 항목이 없거나 비어 있습니다", row)
        # 목록은 시가총액 순이라 같은 티커가 또 나오면 앞의 것을 쓴다
        companies.setdefault(
            ticker.strip().upper(), {"cik": str(cik).zfill(CIK_DIGITS), "name": title.strip()}
        )
    return companies


class EdgarAdapter:
    """미국 공시 목록, 분기 재무, 티커로 기업 찾기."""

    name = "edgar"

    def __init__(
        self,
        config: Config,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        cache_path: Path = CACHE_PATH,
    ) -> None:
        self._contact = config.edgar_contact
        # 연락처는 모든 요청의 헤더에 들어간다. 그 안의 메일 주소만 되돌아와도 가린다
        # (`(mailto:a@b.com)`처럼 적은 경우 포함. 소문자로 바뀌어 오는 경우도 대비한다)
        contact = self._contact or ""
        emails = _EMAIL.findall(contact)
        secrets = [contact, contact.lower(), *emails, *(email.lower() for email in emails)]
        self._caller = HttpCaller(
            self.name, MIN_INTERVAL, secrets=secrets, transport=transport, sleep=sleep
        )
        self._now = now
        self._cache_path = cache_path
        self._cache_lock = threading.Lock()  # 기업 목록은 한 번에 하나만 받는다

    def available(self) -> bool:
        return bool(self._contact)

    def check(self) -> None:
        """`AAPL`의 공시 목록을 한 번 불러 모든 행의 형식을 확인한다."""
        operation = "check"
        payload = self._get(operation, DATA_HOST + SUBMISSIONS_PATH.format(cik=CHECK_CIK))
        if payload is None:
            raise FormatChangedError(self.name, operation, "AAPL의 공시 목록이 없습니다(HTTP 404)")
        try:
            for row in _filing_rows(payload):
                _disclosure(row, CHECK_CIK)
        except _Malformed as exc:
            raise self._format_changed(operation, exc) from exc

    def disclosures(self, corp_id: str, since: dt.datetime) -> list[Disclosure]:
        """기준 시각 이후에 접수된 공시(`filings.recent`). 접수 시각, 접수번호 오름차순이다.

        그 회사가 다른 회사의 지분에 대해 낸 13D·13G 보고는 돌려주지 않는다.
        """
        operation = "disclosures"
        if since.tzinfo is None:
            raise ValueError("since는 시간대가 붙은 시각이어야 합니다")
        cik = self._cik(operation, corp_id)
        if since > self._now():
            return []
        payload = self._get(operation, DATA_HOST + SUBMISSIONS_PATH.format(cik=cik))
        if payload is None:
            return []
        found: dict[str, Disclosure] = {}
        try:
            for row in _filing_rows(payload):
                if _filed_at(row) >= since:
                    item = _disclosure(row, cik)
                    if not _is_own_holding_report(item, cik):
                        found.setdefault(item.source_id, item)
        except _Malformed as exc:
            raise self._format_changed(operation, exc) from exc
        return sorted(found.values(), key=lambda item: (item.filed_at, item.source_id))

    def financials(self, corp_id: str, start_year: int) -> list[FinancialItem]:
        """시작 회계연도부터의 분기 재무. 기말일, 분기, 항목 오름차순이다.

        재무가 없는 회사(ETF는 404, 외국 기업은 `us-gaap` 없음)는 빈 목록이다.
        """
        operation = "financials"
        cik = self._cik(operation, corp_id)
        payload = self._get(operation, DATA_HOST + FACTS_PATH.format(cik=cik))
        if payload is None:
            return []
        facts = payload.get("facts")
        try:
            if not isinstance(facts, dict):
                raise _Malformed("응답에 facts가 없습니다", list(payload))
            return _financial_items(facts, start_year)
        except _Malformed as exc:
            raise self._format_changed(operation, exc) from exc

    def company(self, market: Market, code: str) -> Company | None:
        """티커로 이름과 CIK(10자리)를 찾는다. 목록에 없으면 `None`이다."""
        operation = "company"
        if market != Market.US:
            raise NotSupportedError(self.name, operation, f"지원하지 않는 시장: {market}")
        self._require_contact(operation)
        with self._cache_lock:
            companies = cache.read_companies(
                self._cache_path, self._now(), self.name, ("cik", "name")
            )
            if companies is None:
                companies = self._fetch_companies(operation)
                cache.write_companies(self._cache_path, self._now(), self.name, companies)
        # 목록의 구분 기호는 `-`다(`BRK.B` → `BRK-B`)
        found = companies.get(code.strip().upper().replace(".", "-"))
        if found is None:
            return None
        return Company(name=found["name"], identifier=found["cik"])

    # --- 기업 조회 ---

    def _fetch_companies(self, operation: str) -> dict[str, dict[str, str]]:
        payload = self._get(operation, TICKERS_URL)
        if payload is None:
            raise FormatChangedError(self.name, operation, "기업 목록이 없습니다(HTTP 404)")
        try:
            companies = _companies(payload)
        except _Malformed as exc:
            raise self._format_changed(operation, exc) from exc
        logger.info("%s 기업 목록 갱신: %d곳", self.name, len(companies))
        return companies

    # --- 호출과 오류 판정 ---

    def _require_contact(self, operation: str) -> str:
        if not self._contact:
            raise AuthError(self.name, operation, "연락처(EDGAR_CONTACT)가 설정되지 않았습니다")
        if not (self._contact.isascii() and self._contact.isprintable()):
            # 헤더에 실을 수 없는 글자다. 값은 비밀이라 문구에 적지 않는다
            raise AuthError(
                self.name, operation, "연락처(EDGAR_CONTACT)에 영문·숫자·기호만 쓸 수 있습니다"
            )
        return self._contact

    def _cik(self, operation: str, corp_id: str) -> str:
        """10자리로 채운 CIK. 숫자가 아니면 주소를 만들 수 없다."""
        self._require_contact(operation)
        cik = corp_id.strip()
        if not cik.isascii() or not cik.isdigit() or len(cik) > CIK_DIGITS:
            raise NotSupportedError(self.name, operation, f"CIK가 아닌 식별자: {corp_id!r}")
        return cik.zfill(CIK_DIGITS)

    def _get(self, operation: str, url: str) -> dict[str, Any] | None:
        """JSON 조회 한 번. 404(없는 회사, 재무가 없는 ETF)면 `None`이다."""
        headers = {
            "User-Agent": self._require_contact(operation),
            "Accept-Encoding": "gzip, deflate",
        }
        response = self._caller.request(
            operation, "GET", url, headers=headers, is_temporary=_is_blocked
        )
        if response.status_code == 404:
            return None  # 본문은 JSON이 아니라 XML이다
        if response.status_code != 200:
            cause = f"예상하지 못한 응답(HTTP {response.status_code})"
        else:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                return payload
            cause = "응답이 JSON 객체가 아닙니다"
        # 본문이 수 MB인 응답이 있어 가린 원본은 오류일 때만 만든다
        raise FormatChangedError(self.name, operation, cause, self._caller.sanitize(response.text))

    def _format_changed(self, operation: str, exc: _Malformed) -> FormatChangedError:
        raw = json.dumps(exc.source, ensure_ascii=False, default=str)
        return FormatChangedError(self.name, operation, str(exc), self._caller.sanitize(raw))
