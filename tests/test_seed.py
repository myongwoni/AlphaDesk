from sqlalchemy import func, select
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.models import Setting, Symbol, SymbolCode
from alpha_desk.seed import seed


def _counts(session: Session) -> tuple[int | None, int | None]:
    return (
        session.scalar(select(func.count()).select_from(Symbol)),
        session.scalar(select(func.count()).select_from(Setting)),
    )


def test_seed_inserts_indexes_and_settings(session: Session) -> None:
    seed(session)
    session.commit()
    assert _counts(session) == (5, 4)
    spx = session.scalars(select(Symbol).where(Symbol.code == "SPX")).one()
    assert (spx.market, spx.name, spx.kind, spx.currency) == ("US", "S&P 500", "index", "USD")
    assert (spx.is_watch, spx.is_active) == (False, True)


def test_seed_twice_keeps_count(session: Session) -> None:
    seed(session)
    session.commit()
    seed(session)
    session.commit()
    assert _counts(session) == (5, 4)


def test_seed_keeps_existing_values(session: Session) -> None:
    seed(session)
    settings.put(session, "retention.collect_run_days", 30)
    kospi = session.scalars(select(Symbol).where(Symbol.code == "KOSPI")).one()
    kospi.name = "코스피"
    session.commit()
    seed(session)
    session.commit()
    assert settings.get(session, "retention.collect_run_days") == 30
    assert kospi.name == "코스피"


def test_seed_inserts_index_provider_codes(session: Session) -> None:
    seed(session)
    session.commit()
    seed(session)  # 두 번 넣어도 늘지 않는다
    session.commit()
    rows = session.execute(
        select(Symbol.code, SymbolCode.adapter, SymbolCode.code).join(
            SymbolCode, SymbolCode.symbol_id == Symbol.id
        )
    ).all()
    assert sorted(tuple(row) for row in rows) == [
        ("DJI", "yahoo", "^DJI"),
        ("IXIC", "yahoo", "^IXIC"),
        ("KOSDAQ", "kiwoom", "101"),
        ("KOSPI", "kiwoom", "001"),
        ("SPX", "yahoo", "^GSPC"),
    ]


def test_seed_keeps_existing_provider_code(session: Session) -> None:
    seed(session)
    kospi = session.scalars(select(SymbolCode).where(SymbolCode.code == "001")).one()
    kospi.code = "999"
    session.commit()
    seed(session)
    session.commit()
    assert kospi.code == "999"
