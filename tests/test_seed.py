from sqlalchemy import func, select
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.models import (
    MacroSeries,
    SectorGroup,
    SectorMember,
    Setting,
    Symbol,
    SymbolCode,
)
from alpha_desk.seed import US_SECTOR_GROUPS, US_SYMBOL_NAMES, seed


def _counts(session: Session) -> tuple[int | None, int | None]:
    return (
        session.scalar(select(func.count()).select_from(Symbol)),
        session.scalar(select(func.count()).select_from(Setting)),
    )


def test_seed_inserts_indexes_and_settings(session: Session) -> None:
    seed(session)
    session.commit()
    assert _counts(session) == (125, 33)  # 지수 5, 미장 ETF 25, 후보 95
    spx = session.scalars(select(Symbol).where(Symbol.code == "SPX")).one()
    assert (spx.market, spx.name, spx.kind, spx.currency) == ("US", "S&P 500", "index", "USD")
    assert (spx.is_watch, spx.is_active) == (False, True)


def test_seed_twice_keeps_count(session: Session) -> None:
    seed(session)
    session.commit()
    seed(session)
    session.commit()
    assert _counts(session) == (125, 33)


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
    # 미장 ETF와 후보 종목은 제공자 코드를 넣지 않는다(거래소는 처음 수집할 때 찾는다)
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


def _sector_counts(session: Session) -> tuple[int | None, ...]:
    """그룹, ETF 종목, 주식 종목, 구성 종목 행의 수."""
    return (
        session.scalar(select(func.count()).select_from(SectorGroup)),
        session.scalar(select(func.count()).select_from(Symbol).where(Symbol.kind == "etf")),
        session.scalar(select(func.count()).select_from(Symbol).where(Symbol.kind == "stock")),
        session.scalar(select(func.count()).select_from(SectorMember)),
    )


def _member_codes(session: Session, group_name: str) -> list[str]:
    rows = session.scalars(
        select(Symbol.code)
        .join(SectorMember, SectorMember.symbol_id == Symbol.id)
        .join(SectorGroup, SectorGroup.id == SectorMember.group_id)
        .where(SectorGroup.name == group_name)
    ).all()
    return sorted(rows)


def test_seed_inserts_us_sector_groups(session: Session) -> None:
    seed(session)
    session.commit()
    # 여러 그룹에 걸친 NVDA, AVGO, MSFT, RTX, NEM은 종목 하나다(구성 종목 행은 100개)
    assert _sector_counts(session) == (25, 25, 95, 100)
    groups = session.scalars(select(SectorGroup)).all()
    assert {(group.market, group.kind, group.is_active) for group in groups} == {
        ("US", "etf", True)
    }
    assert all(group.source_code is None for group in groups)
    chips = next(group for group in groups if group.name == "반도체")
    smh = session.get_one(Symbol, chips.etf_symbol_id)
    assert (smh.market, smh.code, smh.kind, smh.currency) == ("US", "SMH", "etf", "USD")
    assert (smh.is_watch, smh.is_active) == (False, True)
    assert _member_codes(session, "반도체") == ["AMD", "AVGO", "MU", "NVDA", "TSM"]
    assert _member_codes(session, "기술") == ["AAPL", "AVGO", "MSFT", "NVDA"]
    nvda = session.scalars(select(Symbol).where(Symbol.code == "NVDA")).one()
    assert (nvda.market, nvda.name, nvda.kind, nvda.currency) == ("US", "NVIDIA", "stock", "USD")
    assert (nvda.is_watch, nvda.is_active) == (False, True)
    member = session.scalars(select(SectorMember).where(SectorMember.symbol_id == nvda.id)).first()
    assert member is not None
    assert (member.return_pct, member.trade_value) == (None, None)


def test_seed_us_sector_data_is_consistent() -> None:
    # 표를 옮기다 생기는 빠짐·중복을 막는다
    etfs = [etf for _, etf, _ in US_SECTOR_GROUPS]
    candidates = {code for _, _, codes in US_SECTOR_GROUPS for code in codes}
    assert len({name for name, _, _ in US_SECTOR_GROUPS}) == len(etfs) == len(set(etfs)) == 25
    assert len(candidates) == 95
    assert not candidates & set(etfs)
    assert set(US_SYMBOL_NAMES) == candidates | set(etfs)
    assert all(name.strip() for name in US_SYMBOL_NAMES.values())


def test_seed_twice_keeps_us_sector_groups(session: Session) -> None:
    seed(session)
    session.commit()
    seed(session)
    session.commit()
    assert _sector_counts(session) == (25, 25, 95, 100)


def test_seed_keeps_existing_watch_symbol(session: Session) -> None:
    # 사용자가 관심종목으로 등록해 둔 종목은 그대로 두고 잇기만 한다
    session.add(
        Symbol(
            market="US",
            code="NVDA",
            name="엔비디아",
            kind="stock",
            currency="USD",
            is_watch=True,
            sec_cik="0001045810",
        )
    )
    session.add(
        Symbol(
            market="US", code="SMH", name="반도체 ETF", kind="etf", currency="USD", is_watch=True
        )
    )
    session.commit()
    seed(session)
    session.commit()
    nvda = session.scalars(select(Symbol).where(Symbol.code == "NVDA")).one()
    assert (nvda.name, nvda.is_watch, nvda.sec_cik) == ("엔비디아", True, "0001045810")
    smh = session.scalars(select(Symbol).where(Symbol.code == "SMH")).one()
    assert (smh.name, smh.is_watch) == ("반도체 ETF", True)
    assert _sector_counts(session) == (25, 25, 95, 100)
    chips = session.scalars(select(SectorGroup).where(SectorGroup.name == "반도체")).one()
    assert chips.etf_symbol_id == smh.id
    assert "NVDA" in _member_codes(session, "반도체")
    assert "NVDA" in _member_codes(session, "기술")


def test_seed_keeps_user_edited_group(session: Session) -> None:
    seed(session)
    chips = session.scalars(select(SectorGroup).where(SectorGroup.name == "반도체")).one()
    chips.is_active = False
    soxx = Symbol(market="US", code="SOXX", name="SOXX", kind="etf", currency="USD")
    intc = Symbol(market="US", code="INTC", name="Intel", kind="stock", currency="USD")
    session.add_all([soxx, intc])
    session.flush()
    chips.etf_symbol_id = soxx.id
    mu = session.scalars(select(Symbol).where(Symbol.code == "MU")).one()
    session.delete(session.get_one(SectorMember, (chips.id, mu.id)))
    session.add(SectorMember(group_id=chips.id, symbol_id=intc.id))
    session.commit()
    seed(session)
    session.commit()
    assert (chips.is_active, chips.etf_symbol_id) == (False, soxx.id)
    assert _member_codes(session, "반도체") == ["AMD", "AVGO", "INTC", "NVDA", "TSM"]
    assert session.scalar(select(func.count()).select_from(SectorGroup)) == 25


def test_seed_keeps_emptied_group(session: Session) -> None:
    # 후보를 모두 지운 그룹에도 다시 채우지 않는다
    seed(session)
    gold = session.scalars(select(SectorGroup).where(SectorGroup.name == "금광")).one()
    for member in session.scalars(select(SectorMember).where(SectorMember.group_id == gold.id)):
        session.delete(member)
    session.commit()
    seed(session)
    session.commit()
    assert _member_codes(session, "금광") == []
