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


def test_m2_defaults(session: Session) -> None:
    assert settings.get(session, "backfill.years") == 5
    assert settings.get(session, "route.daily_bars") == {
        "KR": ["kiwoom"],
        "US": ["kiwoom", "yahoo"],
        "US_INDEX": ["yahoo"],
    }
    assert settings.get(session, "route.investor_flows") == {"KR": ["kiwoom"]}


def test_m3_defaults(session: Session) -> None:
    routes = {"KR": ["dart"], "US": ["edgar"]}
    assert settings.get(session, "route.disclosures") == routes
    assert settings.get(session, "route.financials") == routes
    assert settings.get(session, "backfill.disclosure_days") == 365
    assert settings.get(session, "disclosure.exclude") == {
        "dart": ["임원ㆍ주요주주특정증권등소유상황보고서"],
    }
    # 미국은 받을 서식을 정한다. 국내(`dart`)는 목록이 없어 모두 받는다
    assert settings.get(session, "disclosure.include") == {
        "edgar": [
            "10-K",
            "10-Q",
            "8-K",
            "SCHEDULE 13D",
            "SCHEDULE 13G",
            "SC 13D",
            "SC 13G",
            "DEF 14A",
            "S-1",
            "S-3",
            "S-4",
            "6-K",
            "20-F",
            "40-F",
        ],
    }
