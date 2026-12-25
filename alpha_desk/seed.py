"""초기 데이터. 이미 있는 것은 건드리지 않는다."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.domain import Market, SymbolKind
from alpha_desk.models import Setting, Symbol

# (market, code, name, currency)
INDEX_SYMBOLS: list[tuple[Market, str, str, str]] = [
    (Market.KR, "KOSPI", "KOSPI", "KRW"),
    (Market.KR, "KOSDAQ", "KOSDAQ", "KRW"),
    (Market.US, "SPX", "S&P 500", "USD"),
    (Market.US, "IXIC", "나스닥", "USD"),
    (Market.US, "DJI", "다우", "USD"),
]


def seed(session: Session) -> None:
    """지수 종목과 설정 초기값을 넣는다. 커밋은 부르는 쪽에서 한다."""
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
    for key, value in settings.DEFAULTS.items():
        if session.get(Setting, key) is None:
            settings.put(session, key, value)
    session.flush()
