"""초기 데이터. 이미 있는 것은 건드리지 않는다."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.domain import MacroDisplay, MacroFrequency, Market, SymbolKind
from alpha_desk.models import MacroSeries, Setting, Symbol, SymbolCode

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

_D, _M = MacroFrequency.DAILY, MacroFrequency.MONTHLY
_VALUE, _YOY = MacroDisplay.VALUE, MacroDisplay.YOY

# 거시지표: (code, name, unit, adapter, 출처의 코드, 주기, 표시). 이 순서가 화면의 순서다
MACRO_SERIES: list[tuple[str, str, str, str, str, MacroFrequency, MacroDisplay]] = [
    ("KR_BASE_RATE", "한국 기준금리", "%", "ecos", "722Y001/D/0101000", _D, _VALUE),
    ("KR_BOND_3Y", "국고채 3년", "%", "ecos", "817Y002/D/010200000", _D, _VALUE),
    ("US_FED_RATE", "미국 기준금리", "%", "fred", "DFEDTARU", _D, _VALUE),
    ("US_BOND_10Y", "미국 국채 10년", "%", "yahoo", "^TNX", _D, _VALUE),
    ("USD_KRW", "원/달러", "원", "ecos", "731Y001/D/0000001", _D, _VALUE),
    ("DXY", "달러 인덱스", "-", "yahoo", "DX-Y.NYB", _D, _VALUE),
    ("GOLD", "금 현물", "달러", "goldapi", "XAU", _D, _VALUE),
    ("WTI", "WTI 유가", "달러", "yahoo", "CL=F", _D, _VALUE),
    # 지수를 저장하고 화면에서 전년 같은 달 대비 %로 보여 준다
    ("US_CPI", "미국 소비자물가", "%", "fred", "CPIAUCSL", _M, _YOY),
    ("VIX", "VIX", "-", "yahoo", "^VIX", _D, _VALUE),
]


def seed(session: Session) -> None:
    """지수 종목과 제공자 코드, 거시지표, 설정 초기값을 넣는다. 커밋은 부르는 쪽에서 한다."""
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
    for order, (code, name, unit, adapter, source_code, frequency, display) in enumerate(
        MACRO_SERIES, start=1
    ):
        exists = session.scalar(select(MacroSeries.id).where(MacroSeries.code == code))
        if exists is None:
            session.add(
                MacroSeries(
                    code=code,
                    name=name,
                    unit=unit,
                    adapter=adapter,
                    source_code=source_code,
                    frequency=frequency,
                    display=display,
                    sort_order=order,
                )
            )
    for key, value in settings.DEFAULTS.items():
        if session.get(Setting, key) is None:
            settings.put(session, key, value)
    session.flush()
