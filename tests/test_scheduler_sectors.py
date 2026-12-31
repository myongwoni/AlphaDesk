"""수집 작업에 연결한 섹터 수집과 판정, 그리고 관심종목이 아닌 종목이 새지 않는지."""

import datetime as dt
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from alpha_desk import alerts, leading, models, queries, routing, settings
from alpha_desk.collectors import KST, JobContext, JobResult, sectors
from alpha_desk.domain import (
    Company,
    DailyBar,
    Disclosure,
    FinancialItem,
    InvestorFlow,
    Market,
    Message,
    NewsItem,
    RunStatus,
    SectorGroupKind,
    SectorGroupRef,
    SectorMember,
    SectorSnapshot,
    SymbolKind,
    TemporaryError,
)
from alpha_desk.scheduler import (
    Scheduler,
    collect_financials,
    collect_news,
    disclosures_kr,
    disclosures_us,
)

BAR_COUNT = 70  # 60일 수익률을 구할 수 있는 날이 열흘 나온다
EOK = 100_000_000
SATURDAY = dt.datetime(2026, 12, 26, 3, 0, tzinfo=dt.UTC)  # 두 시장 모두 닫힌 시각


def _bars(
    closes: list[float], volume: int = 1000, trade_value: int | None = None
) -> list[DailyBar]:
    """오늘(한국 날짜)에 끝나는, 하루씩 이어지는 일봉."""
    start = dt.datetime.now(KST).date() - dt.timedelta(days=len(closes) - 1)
    return [
        DailyBar(
            date=start + dt.timedelta(days=offset),
            open=close,
            high=close,
            low=close,
            close=close,
            volume=volume,
            trade_value=trade_value,
        )
        for offset, close in enumerate(closes)
    ]


def _rising(last: float) -> list[float]:
    """100에서 `last`까지 고르게 오르는 종가."""
    return [100 + (last - 100) * offset / (BAR_COUNT - 1) for offset in range(BAR_COUNT)]


FLAT = [100.0] * BAR_COUNT


class FakeProvider:
    """수집기가 부르는 기능을 모두 흉내 내고, 받은 호출을 `(기능, 대상)`으로 적어 두는 가짜 어댑터.

    일봉은 `bars`에 정한 코드만 그 값을, 나머지는 변동 없는 일봉을 돌려준다.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[tuple[str, str]] = []
        self.bars: dict[str, list[DailyBar]] = {}
        self.bar_errors: dict[str, Exception] = {}
        # 테마: 코드 → (이름, 20일 수익률, 60일 수익률, 구성 종목)
        self.themes: dict[str, tuple[str, float, float, list[SectorMember]]] = {}
        self.theme_errors: dict[str, Exception] = {}
        self.sent: list[Message] = []

    def available(self) -> bool:
        return True

    def check(self) -> None:
        return None

    def asked(self, method: str) -> list[str]:
        return [target for name, target in self.calls if name == method]

    def daily_bars(
        self, market: Market, kind: SymbolKind, code: str, start: dt.date, end: dt.date
    ) -> list[DailyBar]:
        code = code.split(":")[-1]  # 키움의 미국 종목은 `거래소:티커`로 온다
        self.calls.append(("daily_bars", code))
        if code in self.bar_errors:
            raise self.bar_errors[code]
        return self.bars.get(code, _bars(FLAT))

    def investor_flows(self, code: str, start: dt.date, end: dt.date) -> list[InvestorFlow]:
        self.calls.append(("investor_flows", code))
        return []

    def market_flow(self, index_code: str, day: dt.date) -> InvestorFlow:
        # 국내 수집 작업이 종목 수급 다음에 시장 수급을 부른다. 시장 수급은 test_flows에서 본다
        return InvestorFlow(date=day, foreign_net=0, institution_net=0, individual_net=0)

    def sector_groups(self, group_kind: SectorGroupKind) -> list[SectorGroupRef]:
        return [SectorGroupRef(code=code, name=theme[0]) for code, theme in self.themes.items()]

    def sector_snapshot(
        self, group_code: str, days: int, *, members: bool = True
    ) -> SectorSnapshot | None:
        self.calls.append(("sector_snapshot", group_code))
        if group_code in self.theme_errors:
            raise self.theme_errors[group_code]
        _, return_20, return_60, stocks = self.themes[group_code]
        return SectorSnapshot(
            code=group_code,
            change_pct=1.5,
            return_pct={20: return_20, 60: return_60}[days],
            members=tuple(stocks) if members else (),
        )

    def company(self, market: Market, code: str) -> Company | None:
        self.calls.append(("company", code))
        return Company(name=code, identifier="00126380" if market == Market.KR else "0000051143")

    def disclosures(self, corp_id: str, since: dt.datetime) -> list[Disclosure]:
        self.calls.append(("disclosures", corp_id))
        return []

    def financials(self, corp_id: str, start_year: int) -> list[FinancialItem]:
        self.calls.append(("financials", corp_id))
        return []

    def news(self, query: str, since: dt.datetime) -> list[NewsItem]:
        self.calls.append(("news", query))
        return []

    def send(self, message: Message) -> None:
        self.sent.append(message)


def _member(code: str, return_pct: float, trade_value: int | None, name: str = "") -> SectorMember:
    return SectorMember(
        code=code, name=name or code, change_pct=0.5, return_pct=return_pct, trade_value=trade_value
    )


# 주도 섹터 명세 3절의 예시. 거래대금이 빈 종목은 주도주 후보에서 빠진다
SHIP_MEMBERS = [
    _member("000101", 40.0, 300 * EOK),
    _member("000102", 32.0, 5000 * EOK),
    _member("000103", 25.0, 1200 * EOK),
    _member("000104", 20.0, 150 * EOK),
    _member("000105", 15.0, 2000 * EOK),
    _member("000106", 8.0, 9000 * EOK),
    _member("0015G0", 50.0, None, "그린광학"),
]


@pytest.fixture(autouse=True)
def providers(monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeProvider]:
    """연결 설정의 이름으로 가짜 어댑터를 등록한다. 앱을 만들기 전에 바꿔야 해 항상 먼저 실행한다.

    알림 채널은 등록하지 않는다. 테마는 장중이 아니고 오늘 값을 받는 때인 것으로 본다(실행 시각에
    따라 건너뛰지 않게).
    """
    names = ("kiwoom", "yahoo", "dart", "edgar", "naver", "finnhub")
    fakes = {name: FakeProvider(name) for name in names}
    factories = [lambda _config, fake=fake: fake for fake in fakes.values()]
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", factories)
    monkeypatch.setattr(sectors, "_is_intraday", lambda _now: False)
    monkeypatch.setattr(sectors, "expected_day", lambda _market, _now: dt.datetime.now(KST).date())
    fakes["kiwoom"].themes = {
        "T01": ("조선", 18.0, 45.0, SHIP_MEMBERS),
        "T02": ("방산", 12.0, 30.0, [_member(f"00020{n}", 5.0, 1000) for n in (1, 2, 3)]),
        # 20일 수익률이 지수(0%)보다 낮아 자격이 없다
        "T03": ("은행", -1.0, 12.0, [_member(f"00030{n}", 5.0, 1000) for n in (1, 2, 3)]),
        # 수익률은 가장 높지만 구성 종목이 3개보다 적어 대상이 아니다
        "T04": ("소형", 30.0, 60.0, [_member(f"00040{n}", 5.0, 1000) for n in (1, 2)]),
    }
    return fakes


@pytest.fixture
def context(app: FastAPI) -> JobContext:
    """초기 데이터가 들어 있는 앱의 DB를 쓰는 작업 문맥."""
    return JobContext(config=app.state.config, session_factory=app.state.session_factory)


@pytest.fixture
def session(app: FastAPI) -> Session:
    with app.state.session_factory() as session:
        yield session


def _run(context: JobContext, session: Session, job: str) -> models.CollectRun:
    Scheduler(context).run_job(job)
    session.expire_all()
    return session.scalars(
        select(models.CollectRun).order_by(models.CollectRun.id.desc()).limit(1)
    ).one()


def _leading_sectors(session: Session, market: Market) -> list[tuple[object, ...]]:
    """주도 섹터 판정 결과. `(날짜, 그룹 이름, 순위, 점수, 상태, 연속 일수)`이고 날짜·순위순이다."""
    rows = session.execute(
        select(
            models.LeadingSectorDaily.date,
            models.SectorGroup.name,
            models.LeadingSectorDaily.rank,
            models.LeadingSectorDaily.score,
            models.LeadingSectorDaily.status,
            models.LeadingSectorDaily.streak_days,
        )
        .join(models.SectorGroup, models.SectorGroup.id == models.LeadingSectorDaily.group_id)
        .where(models.LeadingSectorDaily.market == market)
        .order_by(models.LeadingSectorDaily.date, models.LeadingSectorDaily.rank)
    )
    return [tuple(row) for row in rows]


def _leading_stocks(
    session: Session, market: Market, group_name: str, day: dt.date
) -> list[tuple[object, ...]]:
    """그 그룹의 그 날짜 주도주. `(종목 코드, 수익률, 거래대금)`이고 순위순이다."""
    rows = session.execute(
        select(
            models.Symbol.code,
            models.LeadingStockDaily.return_pct,
            models.LeadingStockDaily.trade_value,
        )
        .join(models.Symbol, models.Symbol.id == models.LeadingStockDaily.symbol_id)
        .join(models.SectorGroup, models.SectorGroup.id == models.LeadingStockDaily.group_id)
        .where(
            models.LeadingStockDaily.market == market,
            models.LeadingStockDaily.date == day,
            models.SectorGroup.name == group_name,
        )
        .order_by(models.LeadingStockDaily.rank)
    )
    return [tuple(row) for row in rows]


def _count(session: Session, model: type[models.Base]) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def _add_watch(session: Session, market: Market, code: str, name: str) -> None:
    currency = "KRW" if market == Market.KR else "USD"
    session.add(
        models.Symbol(
            market=market, code=code, name=name, kind="stock", currency=currency, is_watch=True
        )
    )
    session.commit()


def test_collect_kr_job_stores_themes_and_judges(
    context: JobContext, session: Session, providers: dict[str, FakeProvider]
) -> None:
    today = dt.datetime.now(KST).date()

    run = _run(context, session, "collect_kr")

    # 지수 2개의 일봉 140건과 시장 수급 10건(지수마다 5거래일), 테마 4개, 주도 섹터 2줄
    assert (run.status, run.row_count, run.error_message) == (RunStatus.SUCCESS, 156, None)
    # 수집이 넣은 값(구성 종목 수, 수익률)을 판정이 그대로 읽는다
    assert _leading_sectors(session, Market.KR) == [
        (today, "조선", 1, 100.0, "new", 1),
        (today, "방산", 2, 50.0, "new", 1),
    ]
    # 수익률 상위 5종목 가운데 거래대금순이다. 거래대금은 원 단위 그대로다
    assert _leading_stocks(session, Market.KR, "조선", today) == [
        ("000102", 32.0, 5000 * EOK),
        ("000105", 15.0, 2000 * EOK),
        ("000103", 25.0, 1200 * EOK),
    ]
    assert [code for code, *_ in _leading_stocks(session, Market.KR, "방산", today)] == [
        "000201",
        "000202",
        "000203",
    ]
    ship = session.scalars(
        select(models.SectorDaily)
        .join(models.SectorGroup, models.SectorGroup.id == models.SectorDaily.group_id)
        .where(models.SectorGroup.name == "조선")
    ).one()
    assert (ship.date, ship.member_count, ship.trade_value) == (today, 7, 17650 * EOK)
    # 테마의 구성 종목은 일봉을 받지 않는다
    assert set(providers["kiwoom"].asked("daily_bars")) == {"001", "101"}

    counts = [_count(session, models.LeadingSectorDaily), _count(session, models.LeadingStockDaily)]
    again = _run(context, session, "collect_kr")
    assert again.status == RunStatus.SUCCESS
    assert counts == [2, 6]
    assert counts == [
        _count(session, models.LeadingSectorDaily),
        _count(session, models.LeadingStockDaily),
    ]


def test_collect_kr_job_judges_when_a_theme_failed(
    context: JobContext, session: Session, providers: dict[str, FakeProvider]
) -> None:
    providers["kiwoom"].theme_errors["T02"] = TemporaryError(
        "kiwoom", "sector_snapshot", "시간 초과"
    )

    run = _run(context, session, "collect_kr")

    assert (run.status, run.error_message) == (RunStatus.FAILED, "실패한 대상: KR:theme:T02")
    assert [name for _, name, *_ in _leading_sectors(session, Market.KR)] == ["조선"]


def test_collect_kr_job_skips_sectors_when_benchmark_bars_failed(
    context: JobContext, session: Session, providers: dict[str, FakeProvider]
) -> None:
    kiwoom = providers["kiwoom"]
    kiwoom.bar_errors["001"] = TemporaryError("kiwoom", "daily_bars", "시간 초과")

    run = _run(context, session, "collect_kr")

    assert run.status == RunStatus.FAILED
    assert run.error_message.splitlines() == [
        "실패한 대상: KR:KOSPI, KR:sectors",
        "섹터 수집·판정 안 함: KR (기준 지수 KOSPI 일봉 실패)",
    ]
    assert kiwoom.asked("sector_snapshot") == []
    assert _count(session, models.SectorGroup) == 25  # 초기 데이터의 미장 그룹뿐이다
    assert _count(session, models.LeadingSectorDaily) == 0


def test_collect_kr_job_bars_only_skips_sectors_and_judging(
    context: JobContext, session: Session, providers: dict[str, FakeProvider]
) -> None:
    scheduler = Scheduler(context)

    scheduler.run_now("collect_kr", bars_only=True)  # 종목 등록 뒤의 실행

    run = session.scalars(select(models.CollectRun)).one()
    # 일봉 140건과 시장 수급 10건. 일봉만 받았다고 이력에 남겨 브리핑이 끝난 수집으로 보지 않는다
    assert (run.status, run.row_count, run.error_message) == (RunStatus.SUCCESS, 150, "일봉만 수집")
    assert queries.finished_run_since(session, "collect_kr", run.started_at) is None
    assert set(providers["kiwoom"].asked("daily_bars")) == {"001", "101"}
    assert providers["kiwoom"].asked("sector_snapshot") == []
    assert _count(session, models.SectorGroup) == 25  # 초기 데이터의 미장 그룹뿐이다
    assert _count(session, models.LeadingSectorDaily) == 0

    scheduler.run_now("collect_kr")  # 수집 상태 화면의 "지금 실행"은 섹터까지 한다
    assert len(providers["kiwoom"].asked("sector_snapshot")) == 8
    assert _count(session, models.LeadingSectorDaily) == 2
    full = queries.finished_run_since(session, "collect_kr", run.started_at)
    assert full is not None and full.id != run.id


def test_collect_us_job_bars_only_skips_sectors_and_judging(
    context: JobContext, session: Session
) -> None:
    Scheduler(context).run_now("collect_us", bars_only=True)

    run = session.scalars(select(models.CollectRun)).one()
    assert (run.status, run.error_message) == (RunStatus.SUCCESS, "일봉만 수집")
    assert _count(session, models.PriceDaily) > 0
    assert _count(session, models.SectorDaily) == 0
    assert _count(session, models.LeadingSectorDaily) == 0


def test_collect_kr_job_keeps_bar_results_when_periods_setting_is_bad(
    context: JobContext,
    session: Session,
    providers: dict[str, FakeProvider],
    caplog: pytest.LogCaptureFixture,
) -> None:
    providers["kiwoom"].bar_errors["101"] = TemporaryError("kiwoom", "daily_bars", "시간 초과")
    settings.put(session, "leading.periods", [20, 20])
    session.commit()

    with caplog.at_level(logging.ERROR, logger="alpha_desk.scheduler"):
        run = _run(context, session, "collect_kr")

    # 일봉의 건수(70)와 실패 대상이 남고, 섹터 수집의 오류는 실패 대상과 원인 문구가 된다.
    # 일봉을 받은 지수 하나의 시장 수급 5건이 더해진다
    assert (run.status, run.row_count) == (RunStatus.FAILED, 75)
    first, note = run.error_message.splitlines()
    assert first == "실패한 대상: KR:KOSDAQ, KR:sectors"
    assert note.startswith("섹터 수집 실패: KR (설정 leading.periods는")
    assert "섹터 수집 KR 실패" in caplog.text and "ValueError" in caplog.text
    assert _count(session, models.LeadingSectorDaily) == 0  # 판정은 하지 않는다


def test_collect_us_job_keeps_collected_results_when_judging_hits_db_error(
    monkeypatch: pytest.MonkeyPatch,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def locked(*_args: object) -> JobResult:
        raise OperationalError(
            "DELETE FROM leading_sector_daily", {}, Exception("database is locked")
        )

    monkeypatch.setattr(leading, "judge", locked)

    with caplog.at_level(logging.ERROR, logger="alpha_desk.scheduler"):
        run = _run(context, session, "collect_us")

    assert run.status == RunStatus.FAILED and run.row_count > 0
    first, note = run.error_message.splitlines()  # SQL 문은 이력에 남기지 않는다
    assert first == "실패한 대상: US:leading"
    assert note.startswith("판정 실패: US (") and "database is locked" in note
    assert "판정 US 실패" in caplog.text
    assert _count(session, models.SectorDaily) > 0  # 섹터 수집 결과는 저장되어 있다


def test_collect_us_job_computes_groups_and_judges(
    context: JobContext, session: Session, providers: dict[str, FakeProvider]
) -> None:
    today = dt.datetime.now(KST).date()
    kiwoom = providers["kiwoom"]
    # 미국 일봉에는 거래대금이 없다. 기술 ETF만 오르고 그 후보 넷 가운데 셋이 오른다
    kiwoom.bars = {
        "XLK": _bars(_rising(130.0)),
        "AAPL": _bars(_rising(150.0), volume=2000),
        "MSFT": _bars(_rising(120.0), volume=5000),
        "NVDA": _bars(_rising(110.0), volume=100),
    }

    run = _run(context, session, "collect_us")

    assert (run.status, run.error_message) == (RunStatus.SUCCESS, None)
    # 60일 수익률이 나오는 날부터 열흘이 판정되고, 그동안 기술만 주도 섹터다
    leading = _leading_sectors(session, Market.US)
    assert [row[1:] for row in leading[:1] + leading[-1:]] == [
        ("기술", 1, 100.0, "new", 1),
        ("기술", 1, 100.0, "keep", 10),
    ]
    assert (len(leading), leading[-1][0]) == (10, today)
    # 주도주의 거래대금은 종가 × 거래량(달러)이다. 오르지 않은 AVGO는 후보가 아니다
    stocks = _leading_stocks(session, Market.US, "기술", today)
    assert [(code, value) for code, _, value in stocks] == [
        ("MSFT", 120 * 5000),
        ("AAPL", 150 * 2000),
        ("NVDA", 110 * 100),
    ]
    tech = session.execute(
        select(models.SectorDaily.trade_value, models.SectorDaily.member_count)
        .join(models.SectorGroup, models.SectorGroup.id == models.SectorDaily.group_id)
        .where(models.SectorGroup.name == "기술", models.SectorDaily.date == today)
    ).one()
    assert tuple(tech) == (None, 4)  # 미국 그룹은 거래대금을 비운다


def test_non_watch_symbols_stay_out_of_screens_targets_and_alerts(
    monkeypatch: pytest.MonkeyPatch,
    client: TestClient,
    context: JobContext,
    session: Session,
    providers: dict[str, FakeProvider],
) -> None:
    _add_watch(session, Market.KR, "005930", "삼성전자")
    _add_watch(session, Market.US, "IBM", "아이비엠")
    # 관심종목과 미장 후보 종목이 마지막 날에 똑같이 10% 오른다
    jump = _bars([*FLAT[:-1], 110.0])
    providers["kiwoom"].bars = {"IBM": jump, "AAPL": jump}
    for job in ("collect_kr", "collect_us"):
        assert _run(context, session, job).status == RunStatus.SUCCESS
    auto = session.scalars(select(models.Symbol).where(models.Symbol.code == "0015G0")).one()
    assert (auto.name, auto.is_watch, auto.kind) == ("그린광학", False, "stock")

    # 화면: 자동 등록된 종목과 미장 후보·ETF는 대시보드와 관심종목 화면에 없다
    kr, us, watchlist = (client.get(path).text for path in ("/", "/?market=US", "/admin/watchlist"))
    assert "삼성전자" in kr and "아이비엠" in us
    assert "삼성전자" in watchlist and "아이비엠" in watchlist
    for page in (kr, us, watchlist):
        assert "그린광학" not in page and "000102" not in page
        assert "Apple" not in page and "Technology Select Sector SPDR" not in page
    # 종목 상세는 일봉이 없어도 열린다
    detail = client.get("/symbols/KR/0015G0")
    assert detail.status_code == 200 and "그린광학" in detail.text

    # 수급·공시·재무·뉴스는 관심종목만 받는다
    for job in (disclosures_kr, disclosures_us, collect_financials, collect_news):
        assert job(context).failed_targets == ()
    assert providers["kiwoom"].asked("investor_flows") == ["005930"]
    assert set(providers["dart"].asked("company")) == {"005930"}
    assert set(providers["edgar"].asked("company")) == {"IBM"}
    assert set(providers["dart"].asked("disclosures")) == {"00126380"}
    assert set(providers["edgar"].asked("financials")) == {"0000051143"}
    assert len(providers["naver"].asked("news")) == 1
    assert len(providers["finnhub"].asked("news")) == 1

    # 급등락 알림은 관심종목만 싣는다
    telegram = FakeProvider("telegram")
    monkeypatch.setitem(routing._adapters, "telegram", telegram)
    assert alerts.send_moves(context, Market.US, SATURDAY) == ()
    (message,) = telegram.sent
    text = "\n".join(line for section in message.sections for line in section.lines)
    assert "아이비엠" in text and "Apple" not in text
