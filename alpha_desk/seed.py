"""초기 데이터. 이미 있는 것은 건드리지 않는다."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.domain import MacroDisplay, MacroFrequency, Market, SectorGroupKind, SymbolKind
from alpha_desk.models import (
    MacroSeries,
    SectorGroup,
    SectorMember,
    Setting,
    Symbol,
    SymbolCode,
)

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

# 미장 ETF 그룹: (그룹 이름, 대표 ETF, 주도주 후보). 원본은 leading-sector 4.2절의 표다
US_SECTOR_GROUPS: list[tuple[str, str, tuple[str, ...]]] = [
    ("기술", "XLK", ("AAPL", "MSFT", "NVDA", "AVGO")),
    ("금융", "XLF", ("JPM", "BAC", "GS", "MS")),
    ("헬스케어", "XLV", ("LLY", "UNH", "JNJ", "ABBV")),
    ("경기소비재", "XLY", ("AMZN", "TSLA", "HD", "MCD")),
    ("필수소비재", "XLP", ("COST", "WMT", "PG", "KO")),
    ("에너지", "XLE", ("XOM", "CVX", "COP", "SLB")),
    ("산업재", "XLI", ("GE", "CAT", "RTX", "UNP")),
    ("소재", "XLB", ("LIN", "SHW", "FCX", "NEM")),
    ("유틸리티", "XLU", ("NEE", "SO", "CEG", "VST")),
    ("부동산", "XLRE", ("PLD", "AMT", "EQIX", "WELL")),
    ("커뮤니케이션", "XLC", ("META", "GOOGL", "NFLX", "DIS")),
    ("반도체", "SMH", ("NVDA", "TSM", "AVGO", "AMD", "MU")),
    ("소프트웨어", "IGV", ("MSFT", "ORCL", "CRM", "PLTR", "NOW")),
    ("사이버보안", "CIBR", ("CRWD", "PANW", "FTNT", "ZS")),
    ("방산", "ITA", ("LMT", "RTX", "NOC", "GD")),
    ("원자력·우라늄", "URA", ("CCJ", "UEC", "NXE", "OKLO", "SMR")),
    ("전력망", "GRID", ("ETN", "VRT", "GEV", "PWR")),
    ("태양광", "TAN", ("FSLR", "ENPH", "NXT", "RUN")),
    ("리튬·배터리", "LIT", ("ALB", "SQM", "LAC")),
    ("바이오", "XBI", ("VRTX", "AMGN", "GILD", "REGN")),
    ("지역은행", "KRE", ("RF", "MTB", "CFG", "HBAN")),
    ("주택건설", "XHB", ("DHI", "LEN", "PHM", "TOL")),
    ("금광", "GDX", ("NEM", "AEM", "WPM")),
    ("석유·가스 개발", "XOP", ("EOG", "OXY", "DVN", "FANG")),
    ("비트코인", "IBIT", ("COIN", "MSTR", "MARA")),
]

# 미장 ETF와 후보 종목의 이름. 명세에 이름이 없어 기억으로 적었다(7a 완료 확인에서 대조한다)
US_SYMBOL_NAMES: dict[str, str] = {
    # 대표 ETF
    "XLK": "Technology Select Sector SPDR",
    "XLF": "Financial Select Sector SPDR",
    "XLV": "Health Care Select Sector SPDR",
    "XLY": "Consumer Discretionary Select Sector SPDR",
    "XLP": "Consumer Staples Select Sector SPDR",
    "XLE": "Energy Select Sector SPDR",
    "XLI": "Industrial Select Sector SPDR",
    "XLB": "Materials Select Sector SPDR",
    "XLU": "Utilities Select Sector SPDR",
    "XLRE": "Real Estate Select Sector SPDR",
    "XLC": "Communication Services Select Sector SPDR",
    "SMH": "VanEck Semiconductor ETF",
    "IGV": "iShares Expanded Tech-Software Sector ETF",
    "CIBR": "First Trust NASDAQ Cybersecurity ETF",
    "ITA": "iShares U.S. Aerospace & Defense ETF",
    "URA": "Global X Uranium ETF",
    "GRID": "First Trust NASDAQ Clean Edge Smart Grid Infrastructure",
    "TAN": "Invesco Solar ETF",
    "LIT": "Global X Lithium & Battery Tech ETF",
    "XBI": "SPDR S&P Biotech ETF",
    "KRE": "SPDR S&P Regional Banking ETF",
    "XHB": "SPDR S&P Homebuilders ETF",
    "GDX": "VanEck Gold Miners ETF",
    "XOP": "SPDR S&P Oil & Gas Exploration & Production ETF",
    "IBIT": "iShares Bitcoin Trust ETF",
    # 후보 종목
    "AAPL": "Apple",
    "MSFT": "Microsoft",
    "NVDA": "NVIDIA",
    "AVGO": "Broadcom",
    "JPM": "JPMorgan Chase",
    "BAC": "Bank of America",
    "GS": "Goldman Sachs",
    "MS": "Morgan Stanley",
    "LLY": "Eli Lilly",
    "UNH": "UnitedHealth Group",
    "JNJ": "Johnson & Johnson",
    "ABBV": "AbbVie",
    "AMZN": "Amazon",
    "TSLA": "Tesla",
    "HD": "Home Depot",
    "MCD": "McDonald's",
    "COST": "Costco",
    "WMT": "Walmart",
    "PG": "Procter & Gamble",
    "KO": "Coca-Cola",
    "XOM": "Exxon Mobil",
    "CVX": "Chevron",
    "COP": "ConocoPhillips",
    "SLB": "SLB",
    "GE": "GE Aerospace",
    "CAT": "Caterpillar",
    "RTX": "RTX",
    "UNP": "Union Pacific",
    "LIN": "Linde",
    "SHW": "Sherwin-Williams",
    "FCX": "Freeport-McMoRan",
    "NEM": "Newmont",
    "NEE": "NextEra Energy",
    "SO": "Southern Company",
    "CEG": "Constellation Energy",
    "VST": "Vistra",
    "PLD": "Prologis",
    "AMT": "American Tower",
    "EQIX": "Equinix",
    "WELL": "Welltower",
    "META": "Meta Platforms",
    "GOOGL": "Alphabet",
    "NFLX": "Netflix",
    "DIS": "Walt Disney",
    "TSM": "Taiwan Semiconductor",
    "AMD": "Advanced Micro Devices",
    "MU": "Micron Technology",
    "ORCL": "Oracle",
    "CRM": "Salesforce",
    "PLTR": "Palantir Technologies",
    "NOW": "ServiceNow",
    "CRWD": "CrowdStrike",
    "PANW": "Palo Alto Networks",
    "FTNT": "Fortinet",
    "ZS": "Zscaler",
    "LMT": "Lockheed Martin",
    "NOC": "Northrop Grumman",
    "GD": "General Dynamics",
    "CCJ": "Cameco",
    "UEC": "Uranium Energy",
    "NXE": "NexGen Energy",
    "OKLO": "Oklo",
    "SMR": "NuScale Power",
    "ETN": "Eaton",
    "VRT": "Vertiv",
    "GEV": "GE Vernova",
    "PWR": "Quanta Services",
    "FSLR": "First Solar",
    "ENPH": "Enphase Energy",
    "NXT": "Nextpower",
    "RUN": "Sunrun",
    "ALB": "Albemarle",
    "SQM": "Sociedad Quimica y Minera de Chile",
    "LAC": "Lithium Americas",
    "VRTX": "Vertex Pharmaceuticals",
    "AMGN": "Amgen",
    "GILD": "Gilead Sciences",
    "REGN": "Regeneron Pharmaceuticals",
    "RF": "Regions Financial",
    "MTB": "M&T Bank",
    "CFG": "Citizens Financial Group",
    "HBAN": "Huntington Bancshares",
    "DHI": "D.R. Horton",
    "LEN": "Lennar",
    "PHM": "PulteGroup",
    "TOL": "Toll Brothers",
    "AEM": "Agnico Eagle Mines",
    "WPM": "Wheaton Precious Metals",
    "EOG": "EOG Resources",
    "OXY": "Occidental Petroleum",
    "DVN": "Devon Energy",
    "FANG": "Diamondback Energy",
    "COIN": "Coinbase Global",
    "MSTR": "Strategy",
    "MARA": "MARA Holdings",
}


def _us_symbol_id(session: Session, code: str, kind: SymbolKind) -> int:
    """미국 종목의 id. 없으면 관심종목이 아닌 종목으로 넣고, 있으면 그대로 쓴다."""
    symbol_id = session.scalar(
        select(Symbol.id).where(Symbol.market == Market.US, Symbol.code == code)
    )
    if symbol_id is not None:
        return symbol_id
    symbol = Symbol(
        market=Market.US, code=code, name=US_SYMBOL_NAMES[code], kind=kind, currency="USD"
    )
    session.add(symbol)
    session.flush()  # 새 종목의 id를 받는다
    return symbol.id


def _seed_us_sector_groups(session: Session) -> None:
    """미장 ETF 그룹과 후보 종목을 넣는다. 이미 있는 그룹은 구성 종목까지 건드리지 않는다."""
    for name, etf, candidates in US_SECTOR_GROUPS:
        exists = session.scalar(
            select(SectorGroup.id).where(
                SectorGroup.market == Market.US,
                SectorGroup.kind == SectorGroupKind.ETF,
                SectorGroup.name == name,
            )
        )
        if exists is not None:
            continue
        group = SectorGroup(
            market=Market.US,
            kind=SectorGroupKind.ETF,
            name=name,
            etf_symbol_id=_us_symbol_id(session, etf, SymbolKind.ETF),
        )
        session.add(group)
        session.flush()  # 새 그룹의 id를 받는다
        for code in candidates:
            symbol_id = _us_symbol_id(session, code, SymbolKind.STOCK)
            session.add(SectorMember(group_id=group.id, symbol_id=symbol_id))


def seed(session: Session) -> None:
    """지수 종목과 제공자 코드, 거시지표, 설정 초기값, 미장 섹터 그룹을 넣는다.

    커밋은 부르는 쪽에서 한다.
    """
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
    _seed_us_sector_groups(session)
    session.flush()
