"""초기 데이터. 이미 있는 것은 건드리지 않는다."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.domain import Market, SymbolKind
from alpha_desk.models import Setting, Symbol, SymbolCode

# (market, code, name, currency)
INDEX_SYMBOLS: list[tuple[Market, str, str, str]] = [
    (Market.KR, "KOSPI", "KOSPI", "KRW"),
    (Market.KR, "KOSDAQ", "KOSDAQ", "KRW"),
    (Market.US, "SPX", "S&P 500", "USD"),
    (Market.US, "IXIC", "나스닥", "USD"),
    (Market.US, "DJI", "다우", "USD"),
]

# 공통 코드와 다른 지수의 제공자 코드: (market, code, adapter, 제공자 코드)
INDEX_CODES: list[tuple[Market, str, str, str]] = [
    (Market.KR, "KOSPI", "kiwoom", "001"),
    (Market.KR, "KOSDAQ", "kiwoom", "101"),
    (Market.US, "SPX", "yahoo", "^GSPC"),
    (Market.US, "IXIC", "yahoo", "^IXIC"),
    (Market.US, "DJI", "yahoo", "^DJI"),
]


def seed(session: Session) -> None:
    """지수 종목과 제공자 코드, 설정 초기값을 넣는다. 커밋은 부르는 쪽에서 한다."""
    for market, code, name, currency in INDEX_SYMBOLS:
        exists = session.scalar(
            select(Symbol.id).where(Symbol.market == market, Symbol.code == code)
        )
        if exists is None:
            session.add(
                Symbol(
                    market=market, code=code, name=name, kind=SymbolKind.INDEX, currency=currency
                )
            )
    session.flush()  # 새 지수의 id를 받는다
    for market, code, adapter, provider_code in INDEX_CODES:
        symbol_id = session.scalars(
            select(Symbol.id).where(Symbol.market == market, Symbol.code == code)
        ).one()
        if session.get(SymbolCode, (symbol_id, adapter)) is None:
            session.add(SymbolCode(symbol_id=symbol_id, adapter=adapter, code=provider_code))
    for key, value in settings.DEFAULTS.items():
        if session.get(Setting, key) is None:
            settings.put(session, key, value)
    session.flush()
