from sqlalchemy import func, select
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.models import Setting, Symbol
from alpha_desk.seed import seed


def _counts(session: Session) -> tuple[int | None, int | None]:
    return (
        session.scalar(select(func.count()).select_from(Symbol)),
        session.scalar(select(func.count()).select_from(Setting)),
    )


def test_seed_inserts_indexes_and_settings(session: Session) -> None:
    seed(session)
    session.commit()
    assert _counts(session) == (5, 1)
    spx = session.scalars(select(Symbol).where(Symbol.code == "SPX")).one()
    assert (spx.market, spx.name, spx.kind, spx.currency) == ("US", "S&P 500", "index", "USD")
    assert (spx.is_watch, spx.is_active) == (False, True)


def test_seed_twice_keeps_count(session: Session) -> None:
    seed(session)
    session.commit()
    seed(session)
    session.commit()
    assert _counts(session) == (5, 1)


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
