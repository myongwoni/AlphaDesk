import pytest
from sqlalchemy.orm import Session

from alpha_desk import settings


def test_get_without_row_returns_default(session: Session) -> None:
    assert settings.get(session, "retention.collect_run_days") is None


def test_put_then_get_returns_value(session: Session) -> None:
    settings.put(session, "retention.collect_run_days", 30)
    session.commit()
    assert settings.get(session, "retention.collect_run_days") == 30
    settings.put(session, "retention.collect_run_days", None)
    session.commit()
    assert settings.get(session, "retention.collect_run_days") is None


def test_unknown_key_raises(session: Session) -> None:
    with pytest.raises(KeyError):
        settings.get(session, "no.such.key")
    with pytest.raises(KeyError):
        settings.put(session, "no.such.key", 1)
