from sqlalchemy import func, select
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.models import MacroSeries, Setting, Symbol, SymbolCode
from alpha_desk.seed import seed


def _counts(session: Session) -> tuple[int | None, int | None]:
    return (
        session.scalar(select(func.count()).select_from(Symbol)),
        session.scalar(select(func.count()).select_from(Setting)),
    )


def test_seed_inserts_indexes_and_settings(session: Session) -> None:
    seed(session)
    session.commit()
    assert _counts(session) == (5, 22)
    spx = session.scalars(select(Symbol).where(Symbol.code == "SPX")).one()
    assert (spx.market, spx.name, spx.kind, spx.currency) == ("US", "S&P 500", "index", "USD")
    assert (spx.is_watch, spx.is_active) == (False, True)


def test_seed_twice_keeps_count(session: Session) -> None:
    seed(session)
    session.commit()
    seed(session)
    session.commit()
    assert _counts(session) == (5, 22)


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


def test_seed_adds_new_defaults_to_existing_db(session: Session) -> None:
    # 이전 버전에서 만든 DB: M3 설정 키가 없고 사용자가 바꾼 값이 있다
    seed(session)
    session.delete(session.get(Setting, "disclosure.include"))
    old_exclude = {"dart": ["임원"], "edgar": ["3", "4", "5", "144"]}
    settings.put(session, "disclosure.exclude", old_exclude)
    settings.put(session, "backfill.years", 3)
    session.commit()
    seed(session)
    session.commit()
    assert session.get(Setting, "disclosure.include") is not None
    assert settings.get(session, "disclosure.include") == settings.DEFAULTS["disclosure.include"]
    # 이미 있는 값은 새 초기값으로 덮어쓰지 않는다
    assert settings.get(session, "disclosure.exclude") == old_exclude
    assert settings.get(session, "backfill.years") == 3


def test_seed_inserts_macro_series(session: Session) -> None:
    seed(session)
    session.commit()
    rows = session.scalars(select(MacroSeries).order_by(MacroSeries.sort_order)).all()
    assert [row.sort_order for row in rows] == list(range(1, 11))
    assert all(row.is_active for row in rows)
    found = [
        (row.code, row.name, row.unit, row.adapter, row.source_code, row.frequency, row.display)
        for row in rows
    ]
    assert found == [
        ("KR_BASE_RATE", "한국 기준금리", "%", "ecos", "722Y001/D/0101000", "D", "value"),
        ("KR_BOND_3Y", "국고채 3년", "%", "ecos", "817Y002/D/010200000", "D", "value"),
        ("US_FED_RATE", "미국 기준금리", "%", "fred", "DFEDTARU", "D", "value"),
        ("US_BOND_10Y", "미국 국채 10년", "%", "yahoo", "^TNX", "D", "value"),
        ("USD_KRW", "원/달러", "원", "ecos", "731Y001/D/0000001", "D", "value"),
        ("DXY", "달러 인덱스", "-", "yahoo", "DX-Y.NYB", "D", "value"),
        ("GOLD", "금 현물", "달러", "goldapi", "XAU", "D", "value"),
        ("WTI", "WTI 유가", "달러", "yahoo", "CL=F", "D", "value"),
        ("US_CPI", "미국 소비자물가", "%", "fred", "CPIAUCSL", "M", "yoy"),
        ("VIX", "VIX", "-", "yahoo", "^VIX", "D", "value"),
    ]


def test_seed_keeps_existing_macro_series(session: Session) -> None:
    seed(session)
    gold = session.scalars(select(MacroSeries).where(MacroSeries.code == "GOLD")).one()
    gold.name, gold.is_active, gold.sort_order = "금", False, 99
    session.commit()
    seed(session)
    session.commit()
    assert session.scalar(select(func.count()).select_from(MacroSeries)) == 10
    assert (gold.name, gold.is_active, gold.sort_order) == ("금", False, 99)
