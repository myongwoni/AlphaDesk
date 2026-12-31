"""공통 데이터 형식, 종류가 정해진 값, 어댑터 오류. 어댑터 명세(DG01) 2절·4절을 따른다."""

import datetime as dt
from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar

# --- 종류가 정해진 값 (DB에는 문자열로 저장한다) ---


class Market(StrEnum):
    KR = "KR"
    US = "US"


class SymbolKind(StrEnum):
    STOCK = "stock"
    ETF = "etf"
    INDEX = "index"


class DataKind(StrEnum):
    """어댑터에서 받는 데이터 종류.

    거시지표와 이벤트는 지표·발표마다 어댑터가 정해져 있어 연결 설정(`route.{값}`)이 없다.
    """

    DAILY_BARS = "daily_bars"
    INVESTOR_FLOWS = "investor_flows"
    DISCLOSURES = "disclosures"
    FINANCIALS = "financials"
    MACRO = "macro"
    EVENTS = "events"
    NEWS = "news"
    SECTORS = "sectors"


class RunStatus(StrEnum):
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"


class LoadStatus(StrEnum):
    """관심종목의 일봉 적재 상태."""

    DONE = "done"
    LOADING = "loading"
    FAILED = "failed"
    WAITING = "waiting"


class ErrorKind(StrEnum):
    TEMPORARY = "temporary"
    AUTH = "auth"
    FORMAT_CHANGED = "format_changed"
    NOT_SUPPORTED = "not_supported"
    UNEXPECTED = "unexpected"


class SectorGroupKind(StrEnum):
    THEME = "theme"
    INDUSTRY = "industry"
    ETF = "etf"
    CUSTOM = "custom"


class LeadingStatus(StrEnum):
    """주도 섹터의 상태. `leading_sector_daily.status`에 남긴다."""

    NEW = "new"
    KEEP = "keep"
    EXIT = "exit"


class FiscalPeriod(StrEnum):
    Q1 = "Q1"
    Q2 = "Q2"
    Q3 = "Q3"
    Q4 = "Q4"
    FY = "FY"


class Account(StrEnum):
    REVENUE = "revenue"
    OPERATING_INCOME = "operating_income"
    NET_INCOME = "net_income"
    EQUITY = "equity"
    SHARES = "shares"


class Region(StrEnum):
    KR = "KR"
    US = "US"
    ETC = "ETC"


class EventCategory(StrEnum):
    DATA = "data"
    POLICY = "policy"
    MARKET = "market"
    EARNINGS = "earnings"
    POLITICS = "politics"
    OTHER = "other"


class Importance(StrEnum):
    """이벤트의 중요도. 핵심과 일반 두 단계다."""

    HIGH = "high"
    NORMAL = "normal"


class MacroFrequency(StrEnum):
    """거시지표의 주기. 월간 값의 날짜는 그달 1일이다."""

    DAILY = "D"
    MONTHLY = "M"


class MacroDisplay(StrEnum):
    """거시지표를 보여 주는 방식. `yoy`는 저장한 지수의 전년 같은 달 대비 %다."""

    VALUE = "value"
    YOY = "yoy"


class AlertKind(StrEnum):
    """알림의 종류. 발송 기록(`alert_log.kind`)에 남긴다."""

    DISCLOSURE = "disclosure"
    MOVE = "move"
    BRIEFING = "briefing"
    FORMAT_CHANGED = "format_changed"


class Sentiment(StrEnum):
    """AI가 뉴스 요약에 붙이는 분위기. `news_summary.sentiment`에 남긴다."""

    POSITIVE = "positive"
    NEGATIVE = "negative"
    NEUTRAL = "neutral"


# --- 공통 데이터 형식 (값을 바꿀 수 없다. "(선택)" 항목만 None을 허용한다) ---


@dataclass(frozen=True, kw_only=True, slots=True)
class DailyBar:
    date: dt.date
    open: float
    high: float
    low: float
    close: float
    volume: int
    trade_value: int | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class InvestorFlow:
    date: dt.date
    foreign_net: int
    institution_net: int
    individual_net: int


@dataclass(frozen=True, kw_only=True, slots=True)
class SectorGroupRef:
    """제공자의 섹터 그룹 목록 한 줄. `code`는 제공자의 그룹 코드다."""

    code: str
    name: str


@dataclass(frozen=True, kw_only=True, slots=True)
class SectorMember:
    code: str
    name: str
    change_pct: float
    return_pct: float
    trade_value: int | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class SectorSnapshot:
    """그룹 하나의 일간 등락률과 요청한 기간의 수익률.

    날짜가 없다(제공자가 주지 않는다). 날짜, 구성 종목 수, 거래대금 합은 수집기가 정한다.
    `members`는 구성 종목을 요청하지 않았으면 비어 있다.
    """

    code: str
    change_pct: float
    return_pct: float
    members: tuple[SectorMember, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class Disclosure:
    source_id: str
    title: str
    form_type: str | None = None
    filed_at: dt.datetime
    url: str


@dataclass(frozen=True, kw_only=True, slots=True)
class FinancialItem:
    fiscal_year: int
    fiscal_period: FiscalPeriod
    period_end: dt.date
    account: Account
    value: int
    currency: str


@dataclass(frozen=True, kw_only=True, slots=True)
class Company:
    """종목 코드로 찾은 기업. `identifier`는 DART 고유번호나 SEC CIK다."""

    name: str
    identifier: str


@dataclass(frozen=True, kw_only=True, slots=True)
class NewsItem:
    title: str
    url: str
    publisher: str
    published_at: dt.datetime
    snippet: str


@dataclass(frozen=True, kw_only=True, slots=True)
class MacroPoint:
    date: dt.date
    value: float


@dataclass(frozen=True, kw_only=True, slots=True)
class Event:
    source_id: str
    date: dt.date
    region: Region
    category: EventCategory
    title: str
    symbol: str | None = None
    note: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class MessageSection:
    heading: str | None = None
    lines: tuple[str, ...]
    is_table: bool


@dataclass(frozen=True, kw_only=True, slots=True)
class Message:
    title: str
    sections: tuple[MessageSection, ...]
    url: str | None = None


# --- 어댑터 오류 ---


class AdapterError(Exception):
    """어댑터가 밖으로 내는 오류의 공통 부모."""

    kind: ClassVar[ErrorKind]

    def __init__(
        self, adapter: str, operation: str, cause: str, raw_response: str | None = None
    ) -> None:
        super().__init__(f"[{adapter}] {operation}: {cause}")
        self.adapter = adapter
        self.operation = operation
        self.cause = cause
        self.raw_response = raw_response


class TemporaryError(AdapterError):
    """네트워크 장애, 시간 초과, 호출 한도 초과, 서버 오류."""

    kind = ErrorKind.TEMPORARY


class AuthError(AdapterError):
    """키 없음, 만료, 권한 없음."""

    kind = ErrorKind.AUTH


class FormatChangedError(AdapterError):
    """필수 항목 누락, 형식 불일치."""

    kind = ErrorKind.FORMAT_CHANGED


class NotSupportedError(AdapterError):
    """지원하지 않는 시장·종류."""

    kind = ErrorKind.NOT_SUPPORTED
