from datetime import UTC, datetime, timedelta, timezone

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from alpha_desk.models import Base, CollectRun, Symbol, SymbolCode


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
