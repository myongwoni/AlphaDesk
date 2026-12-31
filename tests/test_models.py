from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from alpha_desk.models import (
    AlertLog,
    Base,
    CollectRun,
    Disclosure,
    Event,
    Financial,
    LeadingSectorDaily,
    LeadingStockDaily,
    MacroSeries,
    MacroValue,
    MarketBriefing,
    News,
    NewsSummary,
    SectorDaily,
    SectorGroup,
    SectorMember,
    SectorReturn,
    Symbol,
    SymbolCode,
)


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


def _alert(kind: str, dedup_key: str, channel: str) -> AlertLog:
    kst = timezone(timedelta(hours=9))
    return AlertLog(
        kind=kind,
        dedup_key=dedup_key,
        channel=channel,
        title="📢 공시 · 삼성전자 (005930)",
        sent_at=datetime(2026, 12, 24, 15, 42, tzinfo=kst),
    )


def test_alert_log_duplicate_key_raises(session: Session) -> None:
    # 종류, 키, 채널 가운데 하나라도 다르면 따로 남긴다
    session.add_all(
        [
            _alert("disclosure", "dart:20261224000123", "telegram"),
            _alert("disclosure", "dart:20261224000123", "discord"),
            _alert("disclosure", "dart:20261224000124", "telegram"),
            _alert("move", "dart:20261224000123", "telegram"),
        ]
    )
    session.flush()
    session.add(_alert("disclosure", "dart:20261224000123", "telegram"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_alert_log_keeps_utc_time(session: Session) -> None:
    alert = _alert("move", "KR:005930:2026-12-24", "telegram")
    session.add(alert)
    session.commit()
    session.expire_all()
    assert alert.sent_at == datetime(2026, 12, 24, 6, 42, tzinfo=UTC)
    assert alert.sent_at.tzinfo is UTC
    assert alert.title == "📢 공시 · 삼성전자 (005930)"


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


def _news(symbol_id: int, url: str) -> News:
    kst = timezone(timedelta(hours=9))
    return News(
        symbol_id=symbol_id,
        url=url,
        title="삼성전자, 4분기 잠정 실적 발표",
        publisher="example.com",
        published_at=datetime(2026, 12, 30, 9, 30, tzinfo=kst),
        snippet="",
        collected_at=datetime(2026, 12, 30, 12, 0, tzinfo=kst),
    )


def test_news_duplicate_url_of_symbol_raises(session: Session) -> None:
    first, second = _symbol(), _symbol("000660")
    session.add_all([first, second])
    session.flush()
    # 같은 기사가 두 종목에 걸리면 종목마다 저장한다
    session.add_all(
        [
            _news(first.id, "https://example.com/a"),
            _news(first.id, "https://example.com/b"),
            _news(second.id, "https://example.com/a"),
        ]
    )
    session.flush()
    session.add(_news(first.id, "https://example.com/a"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_news_keeps_utc_time_and_unknown_symbol_raises(session: Session) -> None:
    symbol = _symbol()
    session.add(symbol)
    session.flush()
    news = _news(symbol.id, "https://example.com/a")
    session.add(news)
    session.commit()
    session.expire_all()
    assert news.published_at == datetime(2026, 12, 30, 0, 30, tzinfo=UTC)
    assert news.published_at.tzinfo is UTC
    assert news.snippet == ""
    session.add(_news(999, "https://example.com/a"))
    with pytest.raises(IntegrityError):
        session.flush()


def _summary(symbol_id: int, day: date, summary: str = "실적 기대가 커졌다") -> NewsSummary:
    return NewsSummary(
        symbol_id=symbol_id,
        date=day,
        summary=summary,
        sentiment="positive",
        model="gemini-helium",
    )


def test_news_summary_duplicate_date_raises(session: Session) -> None:
    symbol = _symbol()
    session.add(symbol)
    session.flush()
    session.add_all(
        [_summary(symbol.id, date(2026, 12, 29)), _summary(symbol.id, date(2026, 12, 30))]
    )
    session.commit()
    session.expire_all()
    saved = session.get(NewsSummary, (symbol.id, date(2026, 12, 30)))
    assert (saved.summary, saved.sentiment, saved.model) == (
        "실적 기대가 커졌다",
        "positive",
        "gemini-helium",
    )
    session.expunge_all()
    session.add(_summary(symbol.id, date(2026, 12, 30), "다시 만든 요약"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_news_summary_unknown_symbol_raises(session: Session) -> None:
    session.add(_summary(999, date(2026, 12, 30)))
    with pytest.raises(IntegrityError):
        session.flush()


def _group(name: str = "조선", kind: str = "theme", market: str = "KR") -> SectorGroup:
    return SectorGroup(market=market, kind=kind, name=name)


def _sector_rows(session: Session) -> tuple[SectorGroup, Symbol]:
    group, symbol = _group(), _symbol()
    session.add_all([group, symbol])
    session.flush()
    return group, symbol


def test_sector_group_duplicate_name_raises_and_defaults(session: Session) -> None:
    # 시장, 종류, 이름 가운데 하나라도 다르면 따로 둔다
    session.add_all([_group(), _group("방위산업"), _group(kind="custom"), _group(market="US")])
    session.commit()
    session.expire_all()
    group = session.scalars(select(SectorGroup).order_by(SectorGroup.id)).first()
    assert (group.is_active, group.source_code, group.etf_symbol_id) == (True, None, None)
    session.add(_group())
    with pytest.raises(IntegrityError):
        session.flush()


def test_sector_group_unknown_etf_raises(session: Session) -> None:
    session.add(SectorGroup(market="US", kind="etf", name="반도체", etf_symbol_id=999))
    with pytest.raises(IntegrityError):
        session.flush()


def test_sector_member_duplicate_raises_and_optional_values(session: Session) -> None:
    group, symbol = _sector_rows(session)
    other = _symbol("000660")
    session.add(other)
    session.flush()
    trade_value = 3_500_000_000_000  # 수조 원
    session.add_all(
        [
            SectorMember(group_id=group.id, symbol_id=symbol.id),
            SectorMember(
                group_id=group.id, symbol_id=other.id, return_pct=-12.5, trade_value=trade_value
            ),
        ]
    )
    session.commit()
    session.expire_all()
    plain = session.get(SectorMember, (group.id, symbol.id))
    assert (plain.return_pct, plain.trade_value) == (None, None)
    filled = session.get(SectorMember, (group.id, other.id))
    assert (filled.return_pct, filled.trade_value) == (-12.5, trade_value)
    session.expunge_all()
    session.add(SectorMember(group_id=group.id, symbol_id=symbol.id))
    with pytest.raises(IntegrityError):
        session.flush()


def test_sector_member_unknown_group_or_symbol_raises(session: Session) -> None:
    group, symbol = _sector_rows(session)
    session.add(SectorMember(group_id=999, symbol_id=symbol.id))
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()
    group = _group()
    session.add(group)
    session.flush()
    session.add(SectorMember(group_id=group.id, symbol_id=999))
    with pytest.raises(IntegrityError):
        session.flush()


def test_sector_daily_duplicate_date_raises_and_optional_values(session: Session) -> None:
    group, _ = _sector_rows(session)
    day = date(2026, 12, 30)
    trade_value = 12_345_678_000_000
    session.add_all(
        [
            SectorDaily(group_id=group.id, date=date(2026, 12, 29), change_pct=1.2),
            SectorDaily(
                group_id=group.id,
                date=day,
                change_pct=-0.8,
                trade_value=trade_value,
                member_count=42,
            ),
        ]
    )
    session.commit()
    session.expire_all()
    plain = session.get(SectorDaily, (group.id, date(2026, 12, 29)))
    assert (plain.trade_value, plain.member_count) == (None, None)
    filled = session.get(SectorDaily, (group.id, day))
    assert (filled.change_pct, filled.trade_value, filled.member_count) == (-0.8, trade_value, 42)
    session.expunge_all()
    session.add(SectorDaily(group_id=group.id, date=day, change_pct=0.0))
    with pytest.raises(IntegrityError):
        session.flush()


def test_sector_return_duplicate_days_raises(session: Session) -> None:
    group, _ = _sector_rows(session)
    day = date(2026, 12, 30)
    # 같은 날짜라도 기간이 다르면 따로 저장한다
    session.add_all(
        [
            SectorReturn(group_id=group.id, date=day, days=20, return_pct=15.5),
            SectorReturn(group_id=group.id, date=day, days=60, return_pct=-3.0),
        ]
    )
    session.flush()
    session.expunge_all()
    session.add(SectorReturn(group_id=group.id, date=day, days=20, return_pct=1.0))
    with pytest.raises(IntegrityError):
        session.flush()


def test_sector_values_unknown_group_raises(session: Session) -> None:
    session.add(SectorDaily(group_id=999, date=date(2026, 12, 30), change_pct=1.0))
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()
    session.add(SectorReturn(group_id=999, date=date(2026, 12, 30), days=20, return_pct=1.0))
    with pytest.raises(IntegrityError):
        session.flush()


def test_leading_sector_duplicate_raises_and_exit_has_no_rank(session: Session) -> None:
    group, _ = _sector_rows(session)
    day = date(2026, 12, 30)
    session.add_all(
        [
            LeadingSectorDaily(
                market="KR",
                date=date(2026, 12, 29),
                group_id=group.id,
                rank=1,
                score=97.5,
                status="new",
                streak_days=1,
            ),
            # 이탈한 날에는 순위 없이 남긴다. 그날 판정 대상이 아니면 점수도 없다
            LeadingSectorDaily(
                market="KR", date=day, group_id=group.id, status="exit", streak_days=1
            ),
        ]
    )
    session.commit()
    session.expire_all()
    left = session.get(LeadingSectorDaily, ("KR", day, group.id))
    assert (left.rank, left.score, left.status, left.streak_days) == (None, None, "exit", 1)
    session.expunge_all()
    session.add(
        LeadingSectorDaily(market="KR", date=day, group_id=group.id, status="keep", streak_days=2)
    )
    with pytest.raises(IntegrityError):
        session.flush()


def test_leading_stock_duplicate_raises_and_keeps_large_value(session: Session) -> None:
    group, symbol = _sector_rows(session)
    day = date(2026, 12, 30)
    trade_value = 2_150_000_000_000

    def row(rank: int) -> LeadingStockDaily:
        return LeadingStockDaily(
            market="KR",
            date=day,
            group_id=group.id,
            symbol_id=symbol.id,
            rank=rank,
            return_pct=33.3,
            trade_value=trade_value,
        )

    session.add(row(1))
    session.commit()
    session.expire_all()
    saved = session.get(LeadingStockDaily, ("KR", day, group.id, symbol.id))
    assert (saved.rank, saved.return_pct, saved.trade_value) == (1, 33.3, trade_value)
    session.expunge_all()
    session.add(row(2))
    with pytest.raises(IntegrityError):
        session.flush()


def test_leading_rows_unknown_group_or_symbol_raise(session: Session) -> None:
    group, _ = _sector_rows(session)
    day = date(2026, 12, 30)
    session.add(
        LeadingSectorDaily(market="KR", date=day, group_id=999, status="new", streak_days=1)
    )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()
    group = _group()
    session.add(group)
    session.flush()
    session.add(
        LeadingStockDaily(
            market="KR",
            date=day,
            group_id=group.id,
            symbol_id=999,
            rank=1,
            return_pct=1.0,
            trade_value=1,
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()


def _briefing(market: str, day: date, **values: object) -> MarketBriefing:
    kst = timezone(timedelta(hours=9))
    return MarketBriefing(
        market=market,
        date=day,
        body="KOSPI 2,650.12 +0.52%",
        created_at=datetime(2026, 12, 30, 19, 0, tzinfo=kst),
        **values,
    )


def test_market_briefing_duplicate_date_raises(session: Session) -> None:
    # 시장이나 날짜가 다르면 따로 남긴다
    day = date(2026, 12, 30)
    session.add_all(
        [_briefing("KR", day), _briefing("US", day), _briefing("KR", date(2026, 12, 29))]
    )
    session.flush()
    session.expunge_all()
    session.add(_briefing("KR", day))
    with pytest.raises(IntegrityError):
        session.flush()


def test_market_briefing_keeps_utc_time_and_optional_ai_text(session: Session) -> None:
    day = date(2026, 12, 30)
    session.add_all([_briefing("KR", day), _briefing("US", day, ai_text="지수가 올랐다.")])
    session.commit()
    session.expire_all()
    kr = session.get_one(MarketBriefing, ("KR", day))
    assert kr.ai_text is None
    assert kr.created_at == datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
    assert kr.created_at.tzinfo is UTC
    assert session.get_one(MarketBriefing, ("US", day)).ai_text == "지수가 올랐다."


def test_market_briefing_requires_body(session: Session) -> None:
    session.add(
        MarketBriefing(
            market="KR", date=date(2026, 12, 30), created_at=datetime(2026, 12, 30, tzinfo=UTC)
        )
    )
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


def _series(code: str = "KR_BASE_RATE") -> MacroSeries:
    return MacroSeries(
        code=code,
        name="한국 기준금리",
        unit="%",
        adapter="ecos",
        source_code="722Y001/D/0101000",
        frequency="D",
        display="value",
        sort_order=1,
    )


def _event(source: str, source_id: str, **values: object) -> Event:
    return Event(
        source=source,
        source_id=source_id,
        date=date(2027, 1, 13),
        region="US",
        category="data",
        importance="high",
        title="미국 소비자물가",
        **values,
    )


def test_macro_series_duplicate_code_raises(session: Session) -> None:
    session.add_all([_series(), _series("USD_KRW")])
    session.flush()
    session.add(_series())
    with pytest.raises(IntegrityError):
        session.flush()


def test_macro_value_duplicate_date_raises(session: Session) -> None:
    series = _series()
    session.add(series)
    session.flush()
    assert series.is_active is True
    session.add_all(
        [
            MacroValue(series_id=series.id, date=date(2026, 12, 23), value=3.25),
            MacroValue(series_id=series.id, date=date(2026, 12, 24), value=3.25),
        ]
    )
    session.flush()
    session.expunge_all()
    session.add(MacroValue(series_id=series.id, date=date(2026, 12, 24), value=3.0))
    with pytest.raises(IntegrityError):
        session.flush()


def test_macro_value_keeps_fraction_and_unknown_series_raises(session: Session) -> None:
    series = _series()
    session.add(series)
    session.flush()
    session.add(MacroValue(series_id=series.id, date=date(2026, 11, 1), value=337.196))
    session.commit()
    session.expire_all()
    assert session.get(MacroValue, (series.id, date(2026, 11, 1))).value == 337.196
    session.add(MacroValue(series_id=999, date=date(2026, 11, 1), value=1.0))
    with pytest.raises(IntegrityError):
        session.flush()


def test_event_duplicate_source_id_raises(session: Session) -> None:
    # 같은 `source_id`라도 출처가 다르면 따로 저장한다
    session.add_all([_event("bls", "cpi:2027-01-13"), _event("fred", "cpi:2027-01-13")])
    session.flush()
    session.add(_event("bls", "cpi:2027-01-13"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_event_defaults_and_related_list(session: Session) -> None:
    plain = _event("rule", "us_option_expiry:2027-01-15")
    linked = _event(
        "bls", "cpi:2027-01-13", related=["US_CPI", "US_BOND_10Y"], note="한국시간 22:30"
    )
    session.add_all([plain, linked])
    session.commit()
    session.expire_all()
    assert (plain.is_active, plain.disabled_by_user) == (True, False)
    assert (plain.symbol_id, plain.related, plain.note) == (None, None, None)
    assert linked.related == ["US_CPI", "US_BOND_10Y"]
    # 관련 지표가 없으면 JSON `null` 글자가 아니라 빈 값으로 저장한다
    empty = session.scalar(select(func.count()).select_from(Event).where(Event.related.is_(None)))
    assert empty == 1


def test_event_unknown_symbol_raises(session: Session) -> None:
    session.add(_event("finnhub", "AAPL:2027:Q1", symbol_id=999))
    with pytest.raises(IntegrityError):
        session.flush()
