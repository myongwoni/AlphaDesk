from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from alpha_desk.models import Base, CollectRun, Disclosure, Financial, Symbol, SymbolCode


def _symbol(code: str = "005930") -> Symbol:
    return Symbol(market="KR", code=code, name="삼성전자", kind="stock", currency="KRW")


def test_migration_matches_models(session: Session) -> None:
    context = MigrationContext.configure(session.connection())
    assert compare_metadata(context, Base.metadata) == []


def test_symbol_duplicate_market_code_raises(session: Session) -> None:
    session.add_all([_symbol(), _symbol()])
    with pytest.raises(IntegrityError):
        session.flush()


def test_symbol_code_duplicate_adapter_raises(session: Session) -> None:
    symbol = _symbol()
    session.add(symbol)
    session.flush()
    session.add(SymbolCode(symbol_id=symbol.id, adapter="yahoo", code="005930.KS"))
    session.flush()
    session.expunge_all()
    session.add(SymbolCode(symbol_id=symbol.id, adapter="yahoo", code="005930.KQ"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_symbol_code_unknown_symbol_raises(session: Session) -> None:
    session.add(SymbolCode(symbol_id=999, adapter="yahoo", code="X"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_collect_run_keeps_utc_time(session: Session) -> None:
    kst = timezone(timedelta(hours=9))
    run = CollectRun(
        job="cleanup", started_at=datetime(2026, 1, 2, 9, 0, tzinfo=kst), status="running"
    )
    session.add(run)
    session.commit()
    session.expire_all()
    assert run.started_at == datetime(2026, 1, 2, 0, 0, tzinfo=UTC)
    assert run.started_at.tzinfo is UTC
    assert run.row_count == 0


def _disclosure(symbol_id: int, source: str, source_id: str) -> Disclosure:
    kst = timezone(timedelta(hours=9))
    return Disclosure(
        symbol_id=symbol_id,
        source=source,
        source_id=source_id,
        title="분기보고서 (2026.09)",
        filed_at=datetime(2026, 11, 14, 0, 0, tzinfo=kst),
        url=f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={source_id}",
    )


def _financial(symbol_id: int, account: str, value: int) -> Financial:
    return Financial(
        symbol_id=symbol_id,
        fiscal_year=2025,
        fiscal_period="FY",
        account=account,
        period_end=date(2025, 12, 31),
        value=value,
        currency="KRW",
        source="dart",
    )


def test_disclosure_duplicate_source_id_of_symbol_raises(session: Session) -> None:
    first, second = _symbol(), _symbol("000660")
    session.add_all([first, second])
    session.flush()
    # 접수번호가 같아도 제공자나 종목이 다르면 따로 저장한다(한 회사의 두 종목은 공시가 같다)
    session.add_all(
        [
            _disclosure(first.id, "dart", "20261114000123"),
            _disclosure(first.id, "edgar", "20261114000123"),
            _disclosure(second.id, "dart", "20261114000123"),
        ]
    )
    session.flush()
    session.add(_disclosure(first.id, "dart", "20261114000123"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_disclosure_keeps_utc_time_and_optional_form_type(session: Session) -> None:
    symbol = _symbol()
    session.add(symbol)
    session.flush()
    disclosure = _disclosure(symbol.id, "dart", "20261114000123")
    session.add(disclosure)
    session.commit()
    session.expire_all()
    assert disclosure.filed_at == datetime(2026, 11, 13, 15, 0, tzinfo=UTC)
    assert disclosure.filed_at.tzinfo is UTC
    assert disclosure.form_type is None


def test_disclosure_unknown_symbol_raises(session: Session) -> None:
    session.add(_disclosure(999, "dart", "20261114000123"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_financial_duplicate_key_raises(session: Session) -> None:
    symbol = _symbol()
    session.add(symbol)
    session.flush()
    session.add_all([_financial(symbol.id, "revenue", 1), _financial(symbol.id, "net_income", 1)])
    session.flush()
    session.expunge_all()
    session.add(_financial(symbol.id, "revenue", 2))
    with pytest.raises(IntegrityError):
        session.flush()


def test_financial_keeps_large_value(session: Session) -> None:
    symbol = _symbol()
    session.add(symbol)
    session.flush()
    revenue = 333_605_900_000_000  # 수백조 원
    session.add(_financial(symbol.id, "revenue", revenue))
    session.commit()
    session.expire_all()
    assert session.get(Financial, (symbol.id, 2025, "FY", "revenue")).value == revenue
