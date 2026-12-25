"""테이블 정의. 컬럼과 고유 키는 DB 명세(DG02) 3절을 따른다."""

from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, Index, UniqueConstraint
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


class UtcDateTime(TypeDecorator[datetime]):
    """시간대가 붙은 UTC 시각. SQLite는 시간대를 저장하지 않으므로 읽을 때 다시 붙인다."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("시간대가 없는 시각은 저장할 수 없습니다")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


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


class Setting(Base):
    __tablename__ = "setting"

    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str]  # JSON 문자열
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)


class CollectRun(Base):
    __tablename__ = "collect_run"
    __table_args__ = (Index("ix_collect_run_job_started_at", "job", "started_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    job: Mapped[str]
    adapter: Mapped[str | None]
    started_at: Mapped[datetime] = mapped_column(UtcDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    status: Mapped[str]
    row_count: Mapped[int] = mapped_column(default=0)
    error_kind: Mapped[str | None]
    error_message: Mapped[str | None]
    raw_response: Mapped[str | None]
