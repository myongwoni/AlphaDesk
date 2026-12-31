"""테이블 정의. 컬럼과 고유 키는 DB 명세(DG02) 3절을 따른다."""

import datetime as dt

from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, Index, UniqueConstraint
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


class UtcDateTime(TypeDecorator[dt.datetime]):
    """시간대가 붙은 UTC 시각. SQLite는 시간대를 저장하지 않으므로 읽을 때 다시 붙인다."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: dt.datetime | None, dialect: Dialect) -> dt.datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("시간대가 없는 시각은 저장할 수 없습니다")
        return value.astimezone(dt.UTC).replace(tzinfo=None)

    def process_result_value(
        self, value: dt.datetime | None, dialect: Dialect
    ) -> dt.datetime | None:
        return None if value is None else value.replace(tzinfo=dt.UTC)


class Base(DeclarativeBase):
    pass


class Symbol(Base):
    __tablename__ = "symbol"
    __table_args__ = (UniqueConstraint("market", "code"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    market: Mapped[str]
    code: Mapped[str]
    name: Mapped[str]
    kind: Mapped[str]
    currency: Mapped[str]
    exchange: Mapped[str | None]
    is_watch: Mapped[bool] = mapped_column(default=False)
    is_active: Mapped[bool] = mapped_column(default=True)
    price_source: Mapped[str | None]
    dart_corp_code: Mapped[str | None]
    sec_cik: Mapped[str | None]


class SymbolCode(Base):
    __tablename__ = "symbol_code"

    symbol_id: Mapped[int] = mapped_column(ForeignKey("symbol.id"), primary_key=True)
    adapter: Mapped[str] = mapped_column(primary_key=True)
    code: Mapped[str]


class PriceDaily(Base):
    """수정주가 기준 일봉."""

    __tablename__ = "price_daily"

    symbol_id: Mapped[int] = mapped_column(ForeignKey("symbol.id"), primary_key=True)
    date: Mapped[dt.date] = mapped_column(primary_key=True)
    open: Mapped[float]
    high: Mapped[float]
    low: Mapped[float]
    close: Mapped[float]
    volume: Mapped[int]
    trade_value: Mapped[int | None]


class InvestorFlowDaily(Base):
    """투자자별 순매수 금액(원). 국내 종목만 있다."""

    __tablename__ = "investor_flow_daily"

    symbol_id: Mapped[int] = mapped_column(ForeignKey("symbol.id"), primary_key=True)
    date: Mapped[dt.date] = mapped_column(primary_key=True)
    foreign_net: Mapped[int]
    institution_net: Mapped[int]
    individual_net: Mapped[int]


class Disclosure(Base):
    """공시. `source`는 어댑터 이름, `source_id`는 제공자의 접수번호다.

    한 회사에 상장 종목이 둘이면(GOOG와 GOOGL) 같은 공시를 종목마다 저장한다.
    """

    __tablename__ = "disclosure"
    __table_args__ = (
        UniqueConstraint("symbol_id", "source", "source_id"),
        Index("ix_disclosure_symbol_id_filed_at", "symbol_id", "filed_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol_id: Mapped[int] = mapped_column(ForeignKey("symbol.id"))
    source: Mapped[str]
    source_id: Mapped[str]
    title: Mapped[str]
    form_type: Mapped[str | None]
    filed_at: Mapped[dt.datetime] = mapped_column(UtcDateTime)
    url: Mapped[str]


class Financial(Base):
    """분기 재무. 회사의 회계연도 기준이며 `period_end`가 그 기간의 마지막 날이다."""

    __tablename__ = "financial"

    symbol_id: Mapped[int] = mapped_column(ForeignKey("symbol.id"), primary_key=True)
    fiscal_year: Mapped[int] = mapped_column(primary_key=True)
    fiscal_period: Mapped[str] = mapped_column(primary_key=True)
    account: Mapped[str] = mapped_column(primary_key=True)
    period_end: Mapped[dt.date]
    # 원화 매출은 수백조 원이어서 32비트 정수를 넘는다
    value: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str]
    source: Mapped[str]


class News(Base):
    """뉴스. 제목, 요약문, 주소만 저장하고 본문은 저장하지 않는다.

    `url`은 제공자가 준 주소다. 같은 기사가 두 종목에 걸리면 종목마다 저장한다.
    `collected_at`은 수집해 넣은 시각이다. AI 요약이 아직 보지 않은 뉴스를 이 시각으로 가린다.
    """

    __tablename__ = "news"
    __table_args__ = (
        UniqueConstraint("symbol_id", "url"),
        Index("ix_news_symbol_id_published_at", "symbol_id", "published_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol_id: Mapped[int] = mapped_column(ForeignKey("symbol.id"))
    url: Mapped[str]
    title: Mapped[str]
    publisher: Mapped[str]
    published_at: Mapped[dt.datetime] = mapped_column(UtcDateTime)
    snippet: Mapped[str]
    collected_at: Mapped[dt.datetime] = mapped_column(UtcDateTime)


class NewsSummary(Base):
    """AI가 쓴 종목별 뉴스 요약. `date`는 함께 만든 브리핑의 날짜(`market_briefing.date`)다.

    `sentiment`는 `positive`·`negative`·`neutral`, `model`은 쓴 모델 이름이다.
    """

    __tablename__ = "news_summary"

    symbol_id: Mapped[int] = mapped_column(ForeignKey("symbol.id"), primary_key=True)
    date: Mapped[dt.date] = mapped_column(primary_key=True)
    summary: Mapped[str]
    sentiment: Mapped[str]
    model: Mapped[str]


class SectorGroup(Base):
    """섹터 그룹. `kind`는 `theme`·`industry`·`etf`·`custom`이다.

    `source_code`는 제공자의 그룹 코드이고 테마는 이 값으로 잇는다. `etf_symbol_id`는 대표 ETF다.
    """

    __tablename__ = "sector_group"
    __table_args__ = (UniqueConstraint("market", "kind", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    market: Mapped[str]
    kind: Mapped[str]
    name: Mapped[str]
    source_code: Mapped[str | None]
    etf_symbol_id: Mapped[int | None] = mapped_column(ForeignKey("symbol.id"))
    is_active: Mapped[bool] = mapped_column(default=True)


class SectorMember(Base):
    """그룹의 현재 구성 종목. 변경 이력은 남기지 않는다.

    `return_pct`(20일 수익률)와 `trade_value`(당일 거래대금, 원)는 테마에만 채우는 마지막
    수집 값이다.
    """

    __tablename__ = "sector_member"

    group_id: Mapped[int] = mapped_column(ForeignKey("sector_group.id"), primary_key=True)
    symbol_id: Mapped[int] = mapped_column(ForeignKey("symbol.id"), primary_key=True)
    return_pct: Mapped[float | None]
    trade_value: Mapped[int | None] = mapped_column(BigInteger)


class SectorDaily(Base):
    """그룹의 일간 값. 날짜는 수집기가 정한다(그 시장 지수의 마지막 일봉 날짜)."""

    __tablename__ = "sector_daily"
    __table_args__ = (Index("ix_sector_daily_date", "date"),)

    group_id: Mapped[int] = mapped_column(ForeignKey("sector_group.id"), primary_key=True)
    date: Mapped[dt.date] = mapped_column(primary_key=True)
    change_pct: Mapped[float]
    trade_value: Mapped[int | None] = mapped_column(BigInteger)
    member_count: Mapped[int | None]


class SectorReturn(Base):
    """그룹의 기간 수익률(%). 기간(`days`, 거래일)을 값으로 저장한다."""

    __tablename__ = "sector_return"
    __table_args__ = (Index("ix_sector_return_date", "date"),)

    group_id: Mapped[int] = mapped_column(ForeignKey("sector_group.id"), primary_key=True)
    date: Mapped[dt.date] = mapped_column(primary_key=True)
    days: Mapped[int] = mapped_column(primary_key=True)
    return_pct: Mapped[float]


class LeadingSectorDaily(Base):
    """주도 섹터 판정 결과. 지우고 다시 계산할 수 있다. `status`는 `new`·`keep`·`exit`다.

    이탈한 날에는 `rank` 없이 한 줄을 남긴다. `streak_days`는 판정한 날을 센다.
    """

    __tablename__ = "leading_sector_daily"

    market: Mapped[str] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("sector_group.id"), primary_key=True)
    rank: Mapped[int | None]
    score: Mapped[float | None]
    status: Mapped[str]
    streak_days: Mapped[int]


class LeadingStockDaily(Base):
    """주도주 판정 결과. `trade_value`는 국장은 원, 미장은 달러(종가 × 거래량)다."""

    __tablename__ = "leading_stock_daily"

    market: Mapped[str] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("sector_group.id"), primary_key=True)
    symbol_id: Mapped[int] = mapped_column(ForeignKey("symbol.id"), primary_key=True)
    rank: Mapped[int]
    return_pct: Mapped[float]
    trade_value: Mapped[int] = mapped_column(BigInteger)


class MarketBriefing(Base):
    """시장 브리핑. `date`는 그 시장 기준 지수의 마지막 일봉 날짜다.

    `body`는 AI 요약 구역을 뺀 시장 브리핑의 글자(서식 없음)다. `ai_text`와 `created_at`은 처음
    만들 때와 AI 문장을 새로 받았을 때만 적는다(`created_at`이 다음 AI 요약의 뉴스 기준 시각이다).
    """

    __tablename__ = "market_briefing"

    market: Mapped[str] = mapped_column(primary_key=True)
    date: Mapped[dt.date] = mapped_column(primary_key=True)
    body: Mapped[str]
    ai_text: Mapped[str | None]
    created_at: Mapped[dt.datetime] = mapped_column(UtcDateTime)


class MacroSeries(Base):
    """거시지표. `adapter`와 `source_code`가 어디서 무엇을 받을지 정한다."""

    __tablename__ = "macro_series"
    __table_args__ = (UniqueConstraint("code"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str]
    name: Mapped[str]
    unit: Mapped[str]
    adapter: Mapped[str]
    source_code: Mapped[str]  # 그 출처의 코드 그대로. ECOS는 `통계표/주기/항목`이다
    frequency: Mapped[str]
    display: Mapped[str]
    sort_order: Mapped[int]
    is_active: Mapped[bool] = mapped_column(default=True)


class MacroValue(Base):
    """거시지표의 값. 월간 값의 `date`는 그달 1일이고, 값이 없는 날은 저장하지 않는다."""

    __tablename__ = "macro_value"

    series_id: Mapped[int] = mapped_column(ForeignKey("macro_series.id"), primary_key=True)
    date: Mapped[dt.date] = mapped_column(primary_key=True)
    value: Mapped[float]


class Event(Base):
    """이벤트. `source`는 어댑터 이름이거나 `rule`(규칙 계산)·`manual`(직접 등록)이다.

    `date`는 그 지역의 현지 날짜다. 시각은 저장하지 않고 필요하면 `note`에 적는다.
    """

    __tablename__ = "event"
    __table_args__ = (UniqueConstraint("source", "source_id"), Index("ix_event_date", "date"))

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str]
    source_id: Mapped[str]
    date: Mapped[dt.date]
    region: Mapped[str]
    category: Mapped[str]
    importance: Mapped[str]
    title: Mapped[str]
    symbol_id: Mapped[int | None] = mapped_column(ForeignKey("symbol.id"))  # 실적 발표만
    # 관련 거시지표의 코드 목록. 비어 있으면 JSON `null`이 아니라 SQL NULL로 둔다
    related: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    note: Mapped[str | None]
    is_active: Mapped[bool] = mapped_column(default=True)
    # 사용자가 관리 화면에서 껐으면 참이다. 수집이 끈 것(발표 연기)과 구분해, 수집이 다시 켜지
    # 않게 한다. 사용자가 다시 켜면 거짓으로 돌린다
    disabled_by_user: Mapped[bool] = mapped_column(default=False)


class Setting(Base):
    __tablename__ = "setting"

    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str]  # JSON 문자열
    updated_at: Mapped[dt.datetime] = mapped_column(UtcDateTime)


class CollectRun(Base):
    __tablename__ = "collect_run"
    __table_args__ = (Index("ix_collect_run_job_started_at", "job", "started_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    job: Mapped[str]
    adapter: Mapped[str | None]
    started_at: Mapped[dt.datetime] = mapped_column(UtcDateTime)
    finished_at: Mapped[dt.datetime | None] = mapped_column(UtcDateTime)
    status: Mapped[str]
    row_count: Mapped[int] = mapped_column(default=0)
    error_kind: Mapped[str | None]
    error_message: Mapped[str | None]
    raw_response: Mapped[str | None]


class AlertLog(Base):
    """알림 발송 기록. 채널이 발송에 성공했을 때만 채널마다 한 줄을 남기고 지우지 않는다.

    `channel`은 어댑터 이름, `title`은 서식을 입히기 전의 메시지 제목이다.
    """

    __tablename__ = "alert_log"
    __table_args__ = (UniqueConstraint("kind", "dedup_key", "channel"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str]
    dedup_key: Mapped[str]
    channel: Mapped[str]
    title: Mapped[str]
    sent_at: Mapped[dt.datetime] = mapped_column(UtcDateTime)
