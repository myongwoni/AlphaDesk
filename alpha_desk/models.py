"""테이블 정의. 컬럼과 고유 키는 DB 명세(DG02) 3절을 따른다."""

import datetime as dt

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, UniqueConstraint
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
