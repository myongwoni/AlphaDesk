"""OpenDART 어댑터(공시, 재무, 기업 조회). 어댑터 명세(DG01) 6.1절의 확인 결과를 따른다."""

import datetime as dt
import io
import json
import logging
import threading
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus
from xml.etree import ElementTree

import httpx

from alpha_desk.adapters import cache
from alpha_desk.adapters.http import HttpCaller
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
)

logger = logging.getLogger(__name__)

HOST = "https://opendart.fss.or.kr/api"
LIST_PATH = "/list.json"
STATEMENT_PATH = "/fnlttSinglAcntAll.json"
STOCK_PATH = "/stockTotqySttus.json"
CORP_CODE_PATH = "/corpCode.xml"
VIEWER_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"

MIN_INTERVAL = 0.3  # 호출 간격(초)
KST = dt.timezone(dt.timedelta(hours=9))
PAGE_SIZE = 100  # 공시 목록 한 쪽의 최대 건수
CHECK_CORP_CODE = "00126380"  # `005930`(삼성전자)의 고유번호
CHECK_DAYS = 7
CACHE_PATH = Path("data/cache/dart_corp_codes.json")
SHARES_CURRENCY = "KRW"  # 주식 수에는 통화가 없어 국내 시장의 통화를 적는다
TOTAL_SHARES_LABEL = "합계"  # 주식 총수 응답에서 보통주와 우선주를 더한 행의 구분(`se`)

STATUS_OK = "000"
STATUS_NO_DATA = "013"
AUTH_STATUSES = ("010", "011", "012", "901")
TEMPORARY_STATUSES = ("020", "800")  # 한도 초과, 점검

# 보고서 코드, 그 보고서가 끝나는 분기, 12월 결산일 때의 기말(월, 일)
# 이 네 값만 쓴다. 틀린 코드는 오류 없이 사업보고서를 돌려준다
REPORTS: tuple[tuple[str, FiscalPeriod, tuple[int, int]], ...] = (
    ("11013", FiscalPeriod.Q1, (3, 31)),
    ("11012", FiscalPeriod.Q2, (6, 30)),
    ("11014", FiscalPeriod.Q3, (9, 30)),
    ("11011", FiscalPeriod.Q4, (12, 31)),
)
CONSOLIDATED = "CFS"
SEPARATE = "OFS"

# 항목마다 찾을 재무제표(`sj_div`)와 계정 ID(앞에서부터). 이름은 보고서마다 달라 쓰지 않는다
# 같은 ID가 자본변동표(`SCE`)와 현금흐름표(`CF`)에도 있어 재무제표를 함께 본다
_INCOME_STATEMENTS = ("IS", "CIS")
_INCOME_ACCOUNTS: dict[Account, tuple[str, ...]] = {
    Account.REVENUE: ("ifrs-full_Revenue",),
    Account.OPERATING_INCOME: (
        "dart_OperatingIncomeLoss",
        "ifrs-full_ProfitLossFromOperatingActivities",
    ),
    Account.NET_INCOME: (
        "ifrs-full_ProfitLossAttributableToOwnersOfParent",
        "ifrs-full_ProfitLoss",
    ),
}
_EQUITY_STATEMENTS = ("BS",)
_EQUITY_IDS = ("ifrs-full_EquityAttributableToOwnersOfParent", "ifrs-full_Equity")
_OLD_PREFIX = "ifrs_"  # 2018년까지의 접두사
_NEW_PREFIX = "ifrs-full_"


def _status(response: httpx.Response) -> tuple[str, str] | None:
    """본문의 `status`와 `message`. 읽을 수 없으면 `None`이다.

    조회는 JSON으로 온다. 기업 목록은 정상이면 zip, 오류면 XML로 온다고 문서에 적혀 있다.
    """
    if response.content[:2] == b"PK":  # zip
        return None
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        if "status" not in payload:
            return None
        return str(payload["status"]), str(payload.get("message", ""))
    try:
        root = ElementTree.fromstring(response.content)
    except ElementTree.ParseError:
        return None
    status = root.findtext("status")
    return (status.strip(), (root.findtext("message") or "").strip()) if status else None


def _is_temporary(response: httpx.Response) -> bool:
    """HTTP 200으로 오는 한도 초과와 점검인지. 공용 호출부가 재시도하게 알려 준다."""
    status = _status(response)
    return status is not None and status[0] in TEMPORARY_STATUSES


# --- 값 변환. 항목이 없거나 형식이 다르면 `ValueError`를 낸다 ---


def _text(row: dict[str, Any], field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 항목이 없거나 비어 있습니다")
    return value.strip()


def _amount(row: dict[str, Any], field: str, *, required: bool = True) -> int | None:
    """쉼표를 뗀 정수. 빈 문자열과 `-`는 없는 값(`None`)이다."""
    value = row.get(field)
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} 항목이 없습니다")
    text = value.strip()
    if text in ("", "-"):
        return None
    try:
        return int(text.replace(",", ""))
    except ValueError as exc:
        raise ValueError(f"{field} 값이 정수가 아닙니다: {text!r}") from exc


def _date(text: str, field: str, pattern: str) -> dt.date:
    try:
        return dt.datetime.strptime(text, pattern).date()
    except ValueError as exc:
        raise ValueError(f"{field} 값이 날짜가 아닙니다: {text!r}") from exc


def _disclosure(row: dict[str, Any]) -> Disclosure:
    rcept_no = _text(row, "rcept_no")
    filed = _date(_text(row, "rcept_dt"), "rcept_dt", "%Y%m%d")
    return Disclosure(
        source_id=rcept_no,
        title=_text(row, "report_nm"),  # 제목 뒤에 공백이 붙어 온다
        # 접수 날짜만 주므로 그날 0시(한국 시각)로 둔다
        filed_at=dt.datetime(filed.year, filed.month, filed.day, tzinfo=KST).astimezone(dt.UTC),
        url=VIEWER_URL.format(rcept_no=rcept_no),
    )


type _Index = dict[tuple[str, str], dict[str, Any]]  # `{(재무제표, 계정 ID): 첫 행}`


def _index(rows: list[dict[str, Any]]) -> _Index:
    """행을 재무제표와 계정 ID로 찾을 수 있게 모은다. 옛 접두사는 지금 것으로 바꾼다.

    두 항목이 아예 없는 행은 형식이 바뀐 것이다. 값이 빈 행은 고를 수 없는 행이라 건너뛴다.
    """
    index: _Index = {}
    for row in rows:
        if "sj_div" not in row or "account_id" not in row:
            raise ValueError("sj_div나 account_id 항목이 없습니다")
        statement, account_id = row["sj_div"], row["account_id"]
        if not isinstance(statement, str) or not isinstance(account_id, str):
            continue
        account_id = account_id.strip()
        if account_id.startswith(_OLD_PREFIX):
            account_id = _NEW_PREFIX + account_id[len(_OLD_PREFIX) :]
        index.setdefault((statement.strip(), account_id), row)
    return index


def _pick(
    index: _Index, statements: tuple[str, ...], account_ids: tuple[str, ...]
) -> dict[str, Any] | None:
    """앞선 계정 ID, 앞선 재무제표 순으로 찾은 첫 행. `IS`와 `CIS`에 모두 있으면 `IS`를 쓴다."""
    for account_id in account_ids:
        for statement in statements:
            if (statement, account_id) in index:
                return index[(statement, account_id)]
    return None


@dataclass(frozen=True, slots=True)
class _Value:
    amount: int | None  # 손익은 그 보고서의 3개월 값(사업보고서는 연간), 잔액은 기말 값
    cumulative: int | None  # 손익의 누적 값. 사업보고서와 잔액에는 없다
    currency: str


@dataclass(frozen=True, slots=True)
class _Report:
    """보고서 하나에서 읽은 값."""

    period_end: dt.date
    values: dict[Account, _Value]
    shares: int | None


def _statement_values(rows: list[dict[str, Any]]) -> dict[Account, _Value]:
    index = _index(rows)
    picked = {
        account: _pick(index, _INCOME_STATEMENTS, account_ids)
        for account, account_ids in _INCOME_ACCOUNTS.items()
    }
    picked[Account.EQUITY] = _pick(index, _EQUITY_STATEMENTS, _EQUITY_IDS)
    values: dict[Account, _Value] = {}
    for account, row in picked.items():
        if row is None:
            continue
        amount = _amount(row, "thstrm_amount")
        cumulative = _amount(row, "thstrm_add_amount", required=False)
        # 3개월 값이 비어도 누적 값이 있으면 4분기 계산에 쓴다
        if amount is not None or cumulative is not None:
            values[account] = _Value(amount, cumulative, _text(row, "currency"))
    return values


def _stock_values(rows: list[dict[str, Any]]) -> tuple[int | None, dt.date | None]:
    """발행주식 총수(보통주와 우선주의 합계)와 기말일. 없는 값은 `None`이다.

    순이익과 자본에는 우선주 몫이 들어 있어 보통주만 세면 PER·PBR이 낮게 나온다. 종류별 행을
    더하지 않고 `합계` 행을 쓴다. 종류별 행은 구분이 잘못 적힌 보고서가 있다(`보통부`).
    """
    shares: int | None = None
    period_end: dt.date | None = None
    for row in rows:
        if _text(row, "se") == TOTAL_SHARES_LABEL and shares is None:
            shares = _amount(row, "istc_totqy")
        stlm_dt = row.get("stlm_dt")
        if period_end is None and isinstance(stlm_dt, str) and stlm_dt.strip() not in ("", "-"):
            period_end = _date(stlm_dt.strip(), "stlm_dt", "%Y-%m-%d")
    return shares, period_end


def _year_items(year: int, reports: dict[FiscalPeriod, _Report]) -> list[FinancialItem]:
    """한 해의 보고서들을 분기 값으로 바꾼다. 4분기 손익은 연간 − 3분기 누적이다.

    사업보고서가 있는데 3분기 값이나 3분기 누적을 구할 수 없으면 그 항목은 연간 값만 돌려준다.
    사업보고서가 아직 없는 해(진행 중인 해)는 있는 분기만 돌려준다.
    """
    items: list[FinancialItem] = []

    def add(report: _Report, period: FiscalPeriod, account: Account, value: int, cur: str) -> None:
        items.append(
            FinancialItem(
                fiscal_year=year,
                fiscal_period=period,
                period_end=report.period_end,
                account=account,
                value=value,
                currency=cur,
            )
        )

    # 잔액 항목: 보고서마다 기말 값이 그대로 있다
    for period, report in reports.items():
        equity = report.values.get(Account.EQUITY)
        if equity is not None and equity.amount is not None:
            add(report, period, Account.EQUITY, equity.amount, equity.currency)
        if report.shares is not None:
            add(report, period, Account.SHARES, report.shares, SHARES_CURRENCY)

    annual = reports.get(FiscalPeriod.Q4)
    for account in _INCOME_ACCOUNTS:
        found = {
            period: (report, report.values[account])
            for period, report in reports.items()
            if account in report.values
        }
        amounts = {period: value.amount for period, (_, value) in found.items()}
        half, nine_months = (
            found[period][1].cumulative if period in found else None
            for period in (FiscalPeriod.Q2, FiscalPeriod.Q3)
        )
        if amounts.get(FiscalPeriod.Q3) is None and half is not None and nine_months is not None:
            amounts[FiscalPeriod.Q3] = nine_months - half  # 3분기 값이 비면 누적의 차로 구한다
        full_year = amounts.get(FiscalPeriod.Q4)
        if annual is not None and full_year is not None:
            currency = found[FiscalPeriod.Q4][1].currency
            if nine_months is None or amounts.get(FiscalPeriod.Q3) is None:
                # 3분기 값이나 누적이 없어 분기를 채울 수 없다. 이 항목은 연간 값만 돌려준다
                add(annual, FiscalPeriod.FY, account, full_year, currency)
                continue
            add(annual, FiscalPeriod.Q4, account, full_year - nine_months, currency)
        for period in (FiscalPeriod.Q1, FiscalPeriod.Q2, FiscalPeriod.Q3):
            amount = amounts.get(period)
            if amount is not None:
                add(found[period][0], period, account, amount, found[period][1].currency)
    return items


class DartAdapter:
    """국내 공시 목록, 분기 재무, 종목 코드로 기업 찾기."""

    name = "dart"

    def __init__(
        self,
        config: Config,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        cache_path: Path = CACHE_PATH,
    ) -> None:
        self._api_key = config.dart_api_key
        # 인증키는 주소에 들어간다. 주소에 적힌 모양도 함께 가린다. 인코딩 방식마다
        # 결과가 달라(공백이 `%20` 또는 `+`) httpx가 실제로 만드는 모양까지 넣는다
        key = self._api_key or ""
        sent = httpx.QueryParams({"crtfc_key": key})
        secrets = [key, quote(key, safe=""), quote_plus(key), str(sent).partition("=")[2]]
        self._caller = HttpCaller(
            self.name, MIN_INTERVAL, secrets=secrets, transport=transport, sleep=sleep
        )
        self._now = now
        self._cache_path = cache_path
        self._cache_lock = threading.Lock()  # 기업 목록은 한 번에 하나만 받는다

    def available(self) -> bool:
        return bool(self._api_key)

    def check(self) -> None:
        """`005930`의 최근 7일 공시 목록을 한 번 부른다. 공시가 없는 주는 정상으로 본다."""
        today = self._today()
        begin = today - dt.timedelta(days=CHECK_DAYS)
        rows, _ = self._disclosure_page("check", CHECK_CORP_CODE, begin, today, 1)
        for row in rows:
            self._parse("check", _disclosure, row)

    def disclosures(self, corp_id: str, since: dt.datetime) -> list[Disclosure]:
        """기준 시각의 날짜(한국)부터 오늘까지 접수된 공시. 접수일, 접수번호 오름차순이다."""
        operation = "disclosures"
        if since.tzinfo is None:
            raise ValueError("since는 시간대가 붙은 시각이어야 합니다")
        begin, today = since.astimezone(KST).date(), self._today()
        if begin > today:
            return []
        found: dict[str, Disclosure] = {}
        page = 1
        while True:
            rows, total_page = self._disclosure_page(operation, corp_id, begin, today, page)
            for row in rows:
                item = self._parse(operation, _disclosure, row)
                found.setdefault(item.source_id, item)  # 정렬을 믿을 수 없어 접수번호로 식별한다
            if not rows or page >= total_page:
                break
            page += 1
        return sorted(found.values(), key=lambda item: (item.filed_at, item.source_id))

    def financials(self, corp_id: str, start_year: int) -> list[FinancialItem]:
        """시작 연도부터 올해까지의 분기 재무. 기말일, 분기, 항목 오름차순이다."""
        operation = "financials"
        items: list[FinancialItem] = []
        fs_div: str | None = None  # 처음으로 자료가 온 구분(연결, 별도)을 끝까지 쓴다
        for year in range(start_year, self._today().year + 1):
            reports: dict[FiscalPeriod, _Report] = {}
            for code, period, month_day in REPORTS:
                rows, fs_div = self._statement(operation, corp_id, year, code, fs_div)
                if rows is None:
                    continue  # 아직 없는 보고서
                values = self._parse(operation, _statement_values, rows)
                shares, period_end = self._stock(operation, corp_id, year, code)
                # 기말일을 받지 못하면 12월 결산으로 본다
                reports[period] = _Report(period_end or dt.date(year, *month_day), values, shares)
            items.extend(_year_items(year, reports))
        return sorted(items, key=lambda item: (item.period_end, item.fiscal_period, item.account))

    def company(self, market: Market, code: str) -> Company | None:
        """종목 코드로 이름과 고유번호를 찾는다. 상장사 목록에 없으면 `None`이다."""
        operation = "company"
        if market != Market.KR:
            raise NotSupportedError(self.name, operation, f"지원하지 않는 시장: {market}")
        if not self.available():
            raise AuthError(self.name, operation, "인증키가 설정되지 않았습니다")
        with self._cache_lock:
            companies = cache.read_companies(
                self._cache_path, self._now(), self.name, ("corp_code", "name")
            )
            if companies is None:
                companies = self._fetch_companies(operation)
                cache.write_companies(self._cache_path, self._now(), self.name, companies)
        found = companies.get(code.strip())
        if found is None:
            return None
        return Company(name=found["name"], identifier=found["corp_code"])

    # --- 공시 ---

    def _today(self) -> dt.date:
        return self._now().astimezone(KST).date()

    def _disclosure_page(
        self, operation: str, corp_id: str, begin: dt.date, end: dt.date, page: int
    ) -> tuple[list[Any], int]:
        """공시 목록 한 쪽과 전체 쪽 수. 자료가 없으면 빈 목록이다."""
        params = {
            "corp_code": corp_id,
            "bgn_de": f"{begin:%Y%m%d}",
            "end_de": f"{end:%Y%m%d}",
            "page_no": str(page),
            "page_count": str(PAGE_SIZE),
        }
        payload = self._get(operation, LIST_PATH, params)
        if payload is None:
            return [], 0
        total_page = payload.get("total_page")
        if not isinstance(total_page, int) or isinstance(total_page, bool):
            raise self._format_changed(operation, "응답에 total_page가 없습니다", payload)
        return self._rows(operation, payload), total_page

    # --- 재무 ---

    def _statement(
        self, operation: str, corp_id: str, year: int, code: str, fs_div: str | None
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        """보고서 하나의 재무제표 행과 쓴 구분. 보고서가 없으면 행 자리가 `None`이다.

        구분이 정해지기 전에는 연결을 먼저 부르고, 자료가 없으면 별도를 부른다.
        둘 다 없으면 그 보고서가 없는 것이므로 구분을 정하지 않고 다음 보고서에서 다시 본다.
        """
        for candidate in (fs_div,) if fs_div else (CONSOLIDATED, SEPARATE):
            params = {
                "corp_code": corp_id,
                "bsns_year": str(year),
                "reprt_code": code,
                "fs_div": candidate,
            }
            payload = self._get(operation, STATEMENT_PATH, params)
            if payload is None:
                continue
            rows = self._rows(operation, payload)
            for row in rows:
                if not isinstance(row, dict):
                    raise self._format_changed(operation, "행이 객체가 아닙니다", row)
                # 다른 보고서가 대신 오면(틀린 코드에 사업보고서를 주는 식) 값이 섞인다
                if row.get("reprt_code") != code or row.get("bsns_year") != str(year):
                    raise self._format_changed(
                        operation, f"요청({year}, {code})과 다른 보고서가 왔습니다", row
                    )
            return rows, candidate
        return None, fs_div

    def _stock(
        self, operation: str, corp_id: str, year: int, code: str
    ) -> tuple[int | None, dt.date | None]:
        """발행주식 총수(보통주와 우선주의 합계)와 기말일."""
        params = {"corp_code": corp_id, "bsns_year": str(year), "reprt_code": code}
        payload = self._get(operation, STOCK_PATH, params)
        if payload is None:
            return None, None
        rows = self._rows(operation, payload)
        return self._parse(operation, _stock_values, rows)

    # --- 기업 조회 ---

    def _fetch_companies(self, operation: str) -> dict[str, dict[str, str]]:
        """기업 목록(zip 안의 XML)을 받아 상장사만 `{종목 코드: 고유번호와 이름}`으로 돌려준다."""
        response = self._request(operation, CORP_CODE_PATH, {})
        if response.content[:2] != b"PK":
            raise self._failure(operation, response)
        companies: dict[str, dict[str, str]] = {}
        try:
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                names = [name for name in archive.namelist() if name.lower().endswith(".xml")]
                if not names:
                    raise ValueError("압축 파일에 XML이 없습니다")
                with archive.open(names[0]) as file:
                    # 회사가 12만 개라 읽은 항목은 바로 비운다
                    for _, element in ElementTree.iterparse(file):
                        if element.tag != "list":
                            continue
                        stock_code = (element.findtext("stock_code") or "").strip()
                        corp_code = (element.findtext("corp_code") or "").strip()
                        corp_name = (element.findtext("corp_name") or "").strip()
                        element.clear()
                        if not stock_code:
                            continue  # 비상장
                        if not corp_code or not corp_name:
                            raise ValueError(f"{stock_code}의 고유번호나 이름이 비어 있습니다")
                        companies[stock_code] = {"corp_code": corp_code, "name": corp_name}
            if not companies:
                raise ValueError("상장사가 한 곳도 없습니다")
        except (zipfile.BadZipFile, ElementTree.ParseError, ValueError) as exc:
            raise FormatChangedError(
                self.name, operation, f"기업 목록을 읽을 수 없습니다: {exc}"
            ) from exc
        logger.info("%s 기업 목록 갱신: 상장사 %d곳", self.name, len(companies))
        return companies

    # --- 호출과 오류 판정 ---

    def _request(self, operation: str, path: str, params: dict[str, str]) -> httpx.Response:
        if not self._api_key:
            raise AuthError(self.name, operation, "인증키가 설정되지 않았습니다")
        return self._caller.request(
            operation,
            "GET",
            HOST + path,
            params={"crtfc_key": self._api_key, **params},
            is_temporary=_is_temporary,
        )

    def _get(self, operation: str, path: str, params: dict[str, str]) -> dict[str, Any] | None:
        """JSON 조회 한 번. 자료 없음(`013`)이면 `None`이다."""
        response = self._request(operation, path, params)
        status = _status(response)
        if status is not None and status[0] == STATUS_NO_DATA:
            return None
        if status is None or status[0] != STATUS_OK:
            raise self._failure(operation, response)
        try:
            payload = response.json()
        except ValueError:  # 정상 상태가 XML로 온 경우
            payload = None
        if not isinstance(payload, dict):
            raise self._format_changed(operation, "응답이 JSON 객체가 아닙니다", response.text)
        return payload

    def _rows(self, operation: str, payload: dict[str, Any]) -> list[Any]:
        rows = payload.get("list")
        if not isinstance(rows, list):
            raise self._format_changed(operation, "응답에 list 목록이 없습니다", payload)
        return rows

    def _parse[T, R](self, operation: str, parse: Callable[[T], R], source: T) -> R:
        """행이나 행 목록을 변환한다. 변환 함수의 `ValueError`는 형식 변경으로 바꾼다."""
        try:
            rows = source if isinstance(source, list) else [source]
            if not all(isinstance(row, dict) for row in rows):
                raise ValueError("행이 객체가 아닙니다")
            return parse(source)
        except ValueError as exc:
            raise self._format_changed(operation, str(exc), source) from exc

    def _format_changed(self, operation: str, cause: str, source: object) -> FormatChangedError:
        raw = source if isinstance(source, str) else json.dumps(source, ensure_ascii=False)
        return FormatChangedError(self.name, operation, cause, self._caller.sanitize(raw))

    def _failure(self, operation: str, response: httpx.Response) -> AdapterError:
        """정상도 자료 없음도 아닌 응답을 오류로 바꾼다. 한도 초과와 점검은 공용 호출부가 거른다."""
        raw = self._caller.sanitize(response.text)
        status = _status(response)
        if status is None:
            cause = f"응답에 status가 없습니다(HTTP {response.status_code})"
            error = AuthError if response.status_code in (401, 403) else FormatChangedError
            return error(self.name, operation, cause, raw)
        cause = self._caller.sanitize(f"status={status[0]} {status[1]}")
        error = AuthError if status[0] in AUTH_STATUSES else FormatChangedError
        return error(self.name, operation, cause, raw)
