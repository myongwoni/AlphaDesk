"""알림 판정, 중복 방지, 발송. 가짜 `Notifier`와 임시 DB로만 시험한다(실제 발송 없음)."""

import datetime as dt
import logging

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from alpha_desk import alerts, models, queries, routing, settings
from alpha_desk.collectors import FormatChange, JobContext, JobResult
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    AlertKind,
    AuthError,
    ErrorKind,
    Market,
    Message,
    SymbolKind,
    TemporaryError,
)
from alpha_desk.messages import KST

NOW = dt.datetime(2026, 12, 24, 9, 0, tzinfo=dt.UTC)  # 한국시간 12-24 18:00
DAY = dt.date(2026, 12, 24)
MAX_AGE = dt.timedelta(hours=72)


class FakeNotifier:
    """받은 메시지를 적어 두는 가짜 알림 채널. `error`를 넣으면 보낼 때 그 오류를 낸다."""

    def __init__(self, name: str, available: bool = True) -> None:
        self.name = name
        self.sent: list[Message] = []
        self.error: Exception | None = None
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        return None

    def send(self, message: Message) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append(message)

    def titles(self) -> list[str]:
        return [message.title for message in self.sent]

    def lines(self) -> list[str]:
        """마지막 메시지의 마지막 구역의 줄."""
        return list(self.sent[-1].sections[-1].lines)


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config=config, session_factory=create_session_factory(engine))


def _register(monkeypatch: pytest.MonkeyPatch, config: Config, *fakes: FakeNotifier) -> None:
    factories = [lambda _config, fake=fake: fake for fake in fakes]
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", factories)
    routing.register_adapters(config)


@pytest.fixture
def channels(monkeypatch: pytest.MonkeyPatch, config: Config) -> tuple[FakeNotifier, FakeNotifier]:
    """설정된 두 채널."""
    telegram, discord = FakeNotifier("telegram"), FakeNotifier("discord")
    _register(monkeypatch, config, telegram, discord)
    return telegram, discord


def _add_symbol(
    session: Session,
    code: str,
    market: Market = Market.KR,
    kind: SymbolKind = SymbolKind.STOCK,
    **values: object,
) -> int:
    values = {"is_watch": True, "name": f"종목{code}", **values}
    currency = "KRW" if market == Market.KR else "USD"
    symbol = models.Symbol(market=market, code=code, kind=kind, currency=currency, **values)
    session.add(symbol)
    session.commit()
    return symbol.id


def _add_disclosure(
    session: Session,
    symbol_id: int,
    source_id: str,
    filed_at: dt.datetime,
    source: str = "edgar",
    form_type: str | None = "8-K",
) -> None:
    session.add(
        models.Disclosure(
            symbol_id=symbol_id,
            source=source,
            source_id=source_id,
            title=f"공시 {source_id}",
            form_type=form_type,
            filed_at=filed_at,
            url=f"https://example.com/{source_id}",
        )
    )
    session.commit()


def _add_bars(session: Session, symbol_id: int, *bars: tuple[dt.date, float]) -> None:
    """(날짜, 종가)로 일봉을 넣는다. 거래량은 모두 같다."""
    for date, close in bars:
        session.add(
            models.PriceDaily(
                symbol_id=symbol_id,
                date=date,
                open=close,
                high=close,
                low=close,
                close=close,
                volume=1000,
            )
        )
    session.commit()


def _add_move(
    session: Session, code: str, close: float, day: dt.date = DAY, **values: object
) -> int:
    """직전 거래일 종가가 10,000이고 `day`의 종가가 `close`인 종목."""
    symbol_id = _add_symbol(session, code, **values)
    _add_bars(session, symbol_id, (day - dt.timedelta(days=1), 10_000), (day, close))
    return symbol_id


def _logs(session: Session) -> list[tuple[str, str, str]]:
    """발송 기록의 (종류, 키, 채널). 넣은 순서다."""
    session.expire_all()
    rows = session.scalars(select(models.AlertLog).order_by(models.AlertLog.id))
    return [(row.kind, row.dedup_key, row.channel) for row in rows]


# --- 공시 ---


def test_send_disclosures_sends_within_max_age_once(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    telegram, discord = channels
    symbol_id = _add_symbol(session, "AAA", Market.US)
    _add_disclosure(session, symbol_id, "old", NOW - MAX_AGE - dt.timedelta(seconds=1))
    _add_disclosure(session, symbol_id, "edge", NOW - MAX_AGE)  # 정확히 72시간은 알린다
    _add_disclosure(session, symbol_id, "new", NOW - dt.timedelta(hours=1), form_type=None)

    assert alerts.send_disclosures(context, Market.US, NOW) == ()

    # 접수순으로 1건에 1개
    assert telegram.titles() == ["📢 공시 · 종목AAA (AAA)"] * 2
    assert [message.sections[0].lines[0] for message in telegram.sent] == [
        "[8-K] 공시 edge",
        "공시 new",
    ]
    assert telegram.sent[0].url == "https://example.com/edge"
    assert discord.titles() == telegram.titles()
    assert _logs(session) == [
        ("disclosure", "edgar:edge", "telegram"),
        ("disclosure", "edgar:new", "telegram"),
        ("disclosure", "edgar:edge", "discord"),
        ("disclosure", "edgar:new", "discord"),
    ]
    log = session.scalars(select(models.AlertLog)).first()
    assert log is not None
    assert (log.title, log.sent_at) == ("📢 공시 · 종목AAA (AAA)", NOW)

    # 다시 실행해도 보내지 않는다
    assert alerts.send_disclosures(context, Market.US, NOW + dt.timedelta(minutes=30)) == ()
    assert len(telegram.sent) == len(discord.sent) == 2


def test_send_disclosures_date_only_counts_from_end_of_day(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    telegram, _ = channels
    symbol_id = _add_symbol(session, "005930")
    filed_at = dt.datetime(2026, 12, 21, tzinfo=KST)  # 날짜만 있는 공시(한국시간 0시 정각)
    _add_disclosure(session, symbol_id, "20261221000001", filed_at, source="dart", form_type=None)
    limit = filed_at + dt.timedelta(days=1) + MAX_AGE  # 그날의 끝에서 72시간

    assert alerts.send_disclosures(context, Market.KR, limit + dt.timedelta(seconds=1)) == ()
    assert telegram.sent == []

    assert alerts.send_disclosures(context, Market.KR, limit) == ()
    assert telegram.sent[0].sections[0].lines == ("공시 20261221000001", "접수 2026-12-21")
    assert ("disclosure", "dart:20261221000001", "telegram") in _logs(session)


def test_send_disclosures_skips_symbols_out_of_scope(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    telegram, _ = channels
    filed_at = NOW - dt.timedelta(hours=1)
    targets = {
        "on": _add_symbol(session, "ON"),
        "off": _add_symbol(session, "OFF", is_active=False),
        "unwatched": _add_symbol(session, "UNWATCHED", is_watch=False),
        "etf": _add_symbol(session, "ETF", kind=SymbolKind.ETF),
        "us": _add_symbol(session, "US", Market.US),
    }
    for source_id, symbol_id in targets.items():
        _add_disclosure(session, symbol_id, source_id, filed_at, source="dart")

    alerts.send_disclosures(context, Market.KR, NOW)

    assert telegram.titles() == ["📢 공시 · 종목ON (ON)"]


def test_send_disclosures_same_filing_of_two_symbols_sent_once(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    telegram, _ = channels
    filed_at = NOW - dt.timedelta(hours=1)
    for code in ("GOOGL", "GOOG"):
        _add_disclosure(session, _add_symbol(session, code, Market.US), "same", filed_at)

    alerts.send_disclosures(context, Market.US, NOW)

    assert telegram.titles() == ["📢 공시 · 종목GOOGL (GOOGL)"]
    assert _logs(session).count(("disclosure", "edgar:same", "telegram")) == 1


def test_send_disclosures_failed_channel_keeps_sent_ones(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    """한 채널이 실패해도 다른 채널에는 가고, 실패한 채널은 다음 실행에서 다시 보낸다."""
    telegram, discord = channels
    symbol_id = _add_symbol(session, "AAA", Market.US)
    _add_disclosure(session, symbol_id, "one", NOW - dt.timedelta(hours=1))
    telegram.error = AuthError("telegram", "sendMessage", "Unauthorized")

    assert alerts.send_disclosures(context, Market.US, NOW) == ("알림 실패: telegram(공시)",)
    assert len(discord.sent) == 1
    assert _logs(session) == [("disclosure", "edgar:one", "discord")]

    telegram.error = None
    assert alerts.send_disclosures(context, Market.US, NOW) == ()
    assert (len(telegram.sent), len(discord.sent)) == (1, 1)


# --- 급등락 ---


def test_send_moves_uses_rounded_threshold(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    telegram, _ = channels
    _add_move(session, "UP", 10_499.6)  # +4.996% → +5.00%
    _add_move(session, "NEAR", 10_499.4)  # +4.994% → +4.99%
    _add_move(session, "DOWN", 9_500.4)  # -4.996% → -5.00%
    _add_move(session, "FLAT", 10_000)
    _add_symbol(session, "NOBARS")

    assert alerts.send_moves(context, Market.KR, NOW) == ()

    assert telegram.titles() == ["🚨 급등락 · 국장 2026-12-24 (목)"]
    # 등락률이 높은 순으로 한 메시지에 묶는다
    assert telegram.lines() == [
        "🔴 +5.00%  10,500  -  종목UP",
        "🔵 -5.00%   9,500  -  종목DOWN",
    ]
    # 기록은 종목마다 한 줄이다(관심종목의 이름순)
    assert _logs(session)[:2] == [
        ("move", "KR:DOWN:2026-12-24", "telegram"),
        ("move", "KR:UP:2026-12-24", "telegram"),
    ]


def test_send_moves_follows_settings(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    telegram, _ = channels
    _add_move(session, "A", 10_300)
    settings.put(session, "alert.move_pct", 2.5)
    settings.put(session, "alert.table_emoji", False)
    session.commit()

    alerts.send_moves(context, Market.KR, NOW)

    assert telegram.lines() == ["+3.00%  10,300  -  종목A"]


def test_send_moves_skips_symbols_behind_base_date(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    """최신 일봉이 기준일보다 앞선 종목과 다른 시장, 꺼진 종목은 판정하지 않는다."""
    telegram, _ = channels
    _add_move(session, "TODAY", 11_000)
    _add_move(session, "STALE", 11_000, day=DAY - dt.timedelta(days=1))
    _add_move(session, "OFF", 11_000, is_active=False)
    _add_move(session, "US", 11_000, market=Market.US)

    alerts.send_moves(context, Market.KR, NOW)

    assert telegram.lines() == ["🔴 +10.00%  11,000  -  종목TODAY"]


def test_send_moves_base_date_includes_index(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    """지수의 최신 일봉이 더 늦으면 그날이 기준일이다. 지수는 알리지 않는다."""
    telegram, _ = channels
    _add_move(session, "STALE", 11_000, day=DAY - dt.timedelta(days=1))
    _add_move(session, "KOSPI", 11_000, kind=SymbolKind.INDEX, is_watch=False)

    assert alerts.send_moves(context, Market.KR, NOW) == ()

    assert telegram.sent == []
    assert _logs(session) == []


def test_send_moves_resends_only_unsent_symbols_per_channel(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    telegram, discord = channels
    _add_move(session, "A", 11_000)
    assert alerts.send_moves(context, Market.KR, NOW) == ()
    # 뒤늦게 B의 일봉이 들어오고, 그 실행에서 텔레그램이 실패한다
    _add_move(session, "B", 9_000)
    telegram.error = TemporaryError("telegram", "sendMessage", "시간 초과")

    assert alerts.send_moves(context, Market.KR, NOW) == ("알림 실패: telegram(급등락)",)

    assert discord.lines() == ["🔵 -10.00%  9,000  -  종목B"]
    assert ("move", "KR:B:2026-12-24", "telegram") not in _logs(session)

    telegram.error = None
    assert alerts.send_moves(context, Market.KR, NOW) == ()

    # 텔레그램에는 남은 종목만 가고, 디스코드에는 다시 가지 않는다
    assert telegram.lines() == ["🔵 -10.00%  9,000  -  종목B"]
    assert (len(telegram.sent), len(discord.sent)) == (2, 2)
    assert sorted(_logs(session)) == sorted(
        ("move", f"KR:{code}:2026-12-24", channel)
        for code in ("A", "B")
        for channel in ("telegram", "discord")
    )


def test_send_moves_failure_log_has_no_message_body(
    session: Session,
    context: JobContext,
    channels: tuple[FakeNotifier, FakeNotifier],
    caplog: pytest.LogCaptureFixture,
) -> None:
    telegram, discord = channels
    _add_move(session, "A", 11_000)
    telegram.error = TemporaryError("telegram", "sendMessage", "시간 초과")

    with caplog.at_level(logging.WARNING):
        notes = alerts.send_moves(context, Market.KR, NOW)

    assert notes == ("알림 실패: telegram(급등락)",)
    assert len(discord.sent) == 1
    assert "telegram" in caplog.text
    assert "시간 초과" in caplog.text
    assert "종목A" not in caplog.text
    assert "11,000" not in caplog.text


def test_send_moves_unexpected_error_is_not_swallowed(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    """어댑터 오류가 아닌 예외는 삼키지 않는다(작업 실행 틀이 처리한다)."""
    telegram, _ = channels
    _add_move(session, "A", 11_000)
    telegram.error = RuntimeError("버그")

    with pytest.raises(RuntimeError):
        alerts.send_moves(context, Market.KR, NOW)


# --- 장중 ---


def _utc(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text).replace(tzinfo=dt.UTC)


def _kst(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text).replace(tzinfo=KST).astimezone(dt.UTC)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_kst("2026-12-24 08:59"), False),
        (_kst("2026-12-24 09:00"), True),
        (_kst("2026-12-24 15:29"), True),
        (_kst("2026-12-24 15:30"), False),
        (_kst("2026-12-26 10:00"), False),  # 토요일
        (_kst("2026-12-27 10:00"), False),  # 일요일
        (_kst("2026-12-24 18:00"), False),  # 예약 수집 시각
    ],
)
def test_is_market_open_kr_boundaries(now: dt.datetime, expected: bool) -> None:
    assert alerts.is_market_open(Market.KR, now) is expected


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # 표준시(UTC-5). 2026-12-24는 목요일이다
        (_utc("2026-12-24 14:29"), False),
        (_utc("2026-12-24 14:30"), True),
        (_utc("2026-12-24 20:59"), True),
        (_utc("2026-12-24 21:00"), False),
        # 서머타임(UTC-4). 2026-07-01은 수요일이다
        (_utc("2026-07-01 13:29"), False),
        (_utc("2026-07-01 13:30"), True),
        (_utc("2026-07-01 19:59"), True),
        (_utc("2026-07-01 20:00"), False),
        (_utc("2026-07-01 20:30"), False),  # 표준시였다면 장중인 시각
        # 한국시간으로는 날짜가 넘어간 시각. 현지 요일로 본다
        (_kst("2026-12-25 00:00"), True),  # 현지 목요일 10:00
        (_kst("2026-12-26 05:00"), True),  # 한국은 토요일, 현지 금요일 15:00
        (_kst("2026-12-28 00:30"), False),  # 한국은 월요일, 현지 일요일 10:30
        # 예약 수집 시각(한국시간 07:30). 표준시 17:30, 서머타임 18:30이다
        (_kst("2026-12-24 07:30"), False),
        (_kst("2026-07-01 07:30"), False),
    ],
)
def test_is_market_open_us_boundaries(now: dt.datetime, expected: bool) -> None:
    assert alerts.is_market_open(Market.US, now) is expected


def test_is_market_open_rejects_naive_time() -> None:
    with pytest.raises(ValueError, match="시간대"):
        alerts.is_market_open(Market.KR, dt.datetime(2026, 12, 24, 10, 0))


def test_send_moves_does_nothing_while_market_is_open(
    session: Session,
    context: JobContext,
    channels: tuple[FakeNotifier, FakeNotifier],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """장중 값으로 알리면 그날 종가로는 다시 알리지 못한다. 장중에는 보내지도 기록하지도 않는다."""
    telegram, discord = channels
    _add_move(session, "A", 11_000)

    with caplog.at_level(logging.INFO, logger="alpha_desk.alerts"):
        assert alerts.send_moves(context, Market.KR, _kst("2026-12-24 10:00")) == ()

    assert telegram.sent == [] and discord.sent == []
    assert _logs(session) == []
    assert "장중" in caplog.text and "국장" in caplog.text
    # 같은 시각에 미장은 닫혀 있어 영향이 없고, 국장도 장이 끝난 뒤에는 알린다
    _add_move(session, "US", 11_000, market=Market.US)
    assert alerts.send_moves(context, Market.US, _kst("2026-12-24 10:00")) == ()
    assert len(telegram.sent) == 1
    assert alerts.send_moves(context, Market.KR, _kst("2026-12-24 15:30")) == ()
    assert (len(telegram.sent), len(discord.sent)) == (2, 2)


# --- 발송 기록 ---


def _add_log(session: Session, kind: AlertKind, key: str, channel: str) -> None:
    session.add(
        models.AlertLog(kind=kind, dedup_key=key, channel=channel, title="먼저 기록", sent_at=NOW)
    )
    session.commit()


def test_dispatch_key_recorded_meanwhile_does_not_fail(
    session: Session,
    context: JobContext,
    channels: tuple[FakeNotifier, FakeNotifier],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """추린 뒤에 다른 실행이 같은 키를 먼저 기록해도 예외 없이 끝나고 다른 채널도 보낸다."""
    telegram, discord = channels
    symbol_id = _add_symbol(session, "AAA", Market.US)
    _add_disclosure(session, symbol_id, "one", NOW - dt.timedelta(hours=1))
    _add_log(session, AlertKind.DISCLOSURE, "edgar:one", "telegram")
    # 기록을 읽은 때에는 없던 것으로 꾸민다
    monkeypatch.setattr(alerts, "_unsent", lambda _session, _kind, _channel, keys: list(keys))

    assert alerts.send_disclosures(context, Market.US, NOW) == ()

    assert (len(telegram.sent), len(discord.sent)) == (1, 1)
    assert sorted(_logs(session)) == [
        ("disclosure", "edgar:one", "discord"),
        ("disclosure", "edgar:one", "telegram"),
    ]


def test_dispatch_records_rest_of_batch_when_one_key_conflicts(
    session: Session,
    context: JobContext,
    channels: tuple[FakeNotifier, FakeNotifier],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """묶음(급등락)의 키 하나가 먼저 기록돼 있어도 나머지 키는 기록된다."""
    _add_move(session, "A", 11_000)
    _add_move(session, "B", 9_000)
    _add_log(session, AlertKind.MOVE, "KR:A:2026-12-24", "telegram")
    monkeypatch.setattr(alerts, "_unsent", lambda _session, _kind, _channel, keys: list(keys))

    assert alerts.send_moves(context, Market.KR, NOW) == ()

    assert sorted(_logs(session)) == sorted(
        ("move", f"KR:{code}:2026-12-24", channel)
        for code in ("A", "B")
        for channel in ("telegram", "discord")
    )
    # 먼저 있던 기록은 고치지 않는다
    titles = session.scalars(
        select(models.AlertLog.title).where(models.AlertLog.dedup_key == "KR:A:2026-12-24")
    ).all()
    assert "먼저 기록" in titles


def test_dispatch_record_failure_does_not_block_other_channel(
    session: Session,
    context: JobContext,
    channels: tuple[FakeNotifier, FakeNotifier],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """보낸 뒤 기록하지 못하면 그 채널만 실패 문구로 남기고 다음 채널로 넘어간다."""
    telegram, discord = channels
    symbol_id = _add_symbol(session, "AAA", Market.US)
    _add_disclosure(session, symbol_id, "one", NOW - dt.timedelta(hours=2))
    _add_disclosure(session, symbol_id, "two", NOW - dt.timedelta(hours=1))
    record = alerts._record

    def failing_record(session: Session, kind: AlertKind, channel: str, *rest: object) -> None:
        if channel == "telegram":
            raise OperationalError("INSERT", {"title": "공시 one"}, Exception("database is locked"))
        record(session, kind, channel, *rest)

    monkeypatch.setattr(alerts, "_record", failing_record)

    with caplog.at_level(logging.WARNING):
        notes = alerts.send_disclosures(context, Market.US, NOW)

    assert notes == ("알림 실패: telegram(공시)",)
    # 텔레그램은 첫 메시지에서 멈추고, 디스코드에는 둘 다 가서 기록된다
    assert (len(telegram.sent), len(discord.sent)) == (1, 2)
    assert _logs(session) == [
        ("disclosure", "edgar:one", "discord"),
        ("disclosure", "edgar:two", "discord"),
    ]
    assert "telegram" in caplog.text and "OperationalError" in caplog.text
    assert "공시 one" not in caplog.text  # 메시지의 제목은 로그에 없다


def test_big_moves_skips_quotes_behind_base_date(session: Session) -> None:
    """알림과 대시보드가 함께 쓰는 판정. 기준일은 지수까지 넣어 가장 늦은 날이다."""
    _add_move(session, "TODAY", 11_000)
    _add_move(session, "STALE", 11_000, day=DAY - dt.timedelta(days=1))
    _add_move(session, "FLAT", 10_100)
    watch = queries.quotes(session, queries.watchlist(session, Market.KR))

    day, moved = alerts.big_moves(watch, [], 5)
    assert day == DAY and [quote.symbol.code for quote in moved] == ["TODAY"]

    # 지수가 하루 더 늦으면 관심종목은 모두 지난 날짜다
    next_day = DAY + dt.timedelta(days=1)
    _add_move(session, "KOSPI", 10_000, day=next_day, kind=SymbolKind.INDEX, is_watch=False)
    indices = queries.quotes(session, queries.indices(session, Market.KR))
    assert alerts.big_moves(watch, indices, 5) == (next_day, [])
    assert alerts.big_moves([], [], 5) == (None, [])


@pytest.mark.parametrize(
    ("change_pct", "expected"),
    [(4.995, True), (4.994, False), (-4.995, True), (-4.994, False), (5, True), (None, False)],
)
def test_is_big_move_boundary(change_pct: float | None, expected: bool) -> None:
    assert alerts.is_big_move(change_pct, 5) is expected


# --- 형식 변경 ---


def test_send_format_changes_once_a_day_per_adapter(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    telegram, discord = channels
    changes = [
        FormatChange("kiwoom", "필수 항목 누락: cur_prc"),
        FormatChange("kiwoom", "필수 항목 누락: trde_qty"),
        FormatChange("yahoo", "날짜 형식 불일치"),
        FormatChange("telegram", "ok 없음"),  # 알림 어댑터의 오류는 알리지 않는다
    ]

    assert alerts.send_format_changes(context, "국내 수집", changes, NOW) == ()

    assert telegram.titles() == [
        "⚠️ 형식 변경 · kiwoom · 국내 수집",
        "⚠️ 형식 변경 · yahoo · 국내 수집",
    ]
    assert telegram.sent[0].sections[0].lines[0] == "필수 항목 누락: cur_prc"
    assert discord.titles() == telegram.titles()
    assert _logs(session)[:2] == [
        ("format_changed", "kiwoom:국내 수집:2026-12-24", "telegram"),
        ("format_changed", "yahoo:국내 수집:2026-12-24", "telegram"),
    ]

    # 같은 날에는 원인이 달라도 다시 보내지 않는다. 한국 날짜가 바뀌기 직전까지다
    later = dt.datetime(2026, 12, 24, 14, 59, tzinfo=dt.UTC)  # 한국시간 23:59
    other = [FormatChange("kiwoom", "다른 원인")]
    assert alerts.send_format_changes(context, "국내 수집", other, later) == ()
    assert len(telegram.sent) == 2

    # 다른 작업은 따로 알린다
    assert alerts.send_format_changes(context, "미국 수집", other, later) == ()
    assert telegram.titles()[-1] == "⚠️ 형식 변경 · kiwoom · 미국 수집"

    # 한국 날짜가 바뀌면 다시 알린다
    next_day = dt.datetime(2026, 12, 24, 15, 0, tzinfo=dt.UTC)  # 한국시간 12-25 00:00
    assert alerts.send_format_changes(context, "국내 수집", other, next_day) == ()
    assert len(telegram.sent) == 4
    assert ("format_changed", "kiwoom:국내 수집:2026-12-25", "discord") in _logs(session)


def test_send_format_changes_failed_channel_returns_note(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    telegram, discord = channels
    discord.error = TemporaryError("discord", "send", "서버 오류")

    notes = alerts.send_format_changes(context, "공시", [FormatChange("dart", "원인")], NOW)

    assert notes == ("알림 실패: discord(형식 변경)",)
    assert _logs(session) == [("format_changed", "dart:공시:2026-12-24", "telegram")]


# --- 증시 브리핑 ---


def _briefing_parts(*parts: str) -> dict[str, Message]:
    """메시지 구분별 브리핑 메시지. 제목이 구분 이름이다."""
    return {part: Message(title=part, sections=()) for part in parts}


def test_send_briefing_sends_both_messages_once_per_channel(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    telegram, discord = channels
    parts = _briefing_parts("market", "watch")

    assert alerts.send_briefing(context, Market.KR, DAY, parts, NOW) == JobResult()

    # 시장 브리핑 다음에 관심종목 요약이 간다
    assert telegram.titles() == discord.titles() == ["market", "watch"]
    assert _logs(session) == [
        ("briefing", "KR:2026-12-24:market", "telegram"),
        ("briefing", "KR:2026-12-24:watch", "telegram"),
        ("briefing", "KR:2026-12-24:market", "discord"),
        ("briefing", "KR:2026-12-24:watch", "discord"),
    ]

    # 같은 날 다시 실행해도 가지 않는다. 다른 시장과 다른 날짜는 따로 간다
    assert alerts.send_briefing(context, Market.KR, DAY, parts, NOW) == JobResult()
    assert len(telegram.sent) == 2
    alerts.send_briefing(context, Market.US, DAY, _briefing_parts("market"), NOW)
    alerts.send_briefing(context, Market.KR, DAY + dt.timedelta(days=1), parts, NOW)
    assert telegram.titles()[2:] == ["market", "market", "watch"]
    assert ("briefing", "US:2026-12-24:market", "discord") in _logs(session)


def test_send_briefing_failed_channel_is_failed_target_and_gets_resent(
    session: Session,
    context: JobContext,
    channels: tuple[FakeNotifier, FakeNotifier],
    caplog: pytest.LogCaptureFixture,
) -> None:
    telegram, discord = channels
    telegram.error = TemporaryError("telegram", "send", "서버 오류")
    parts = _briefing_parts("market", "watch")

    with caplog.at_level(logging.WARNING):
        result = alerts.send_briefing(context, Market.KR, DAY, parts, NOW)

    # 발송 실패가 작업 실패다. 실패 대상은 채널 이름이고 다른 채널은 막지 않는다
    assert result == JobResult(failed_targets=("telegram",), notes=("알림 실패: telegram(브리핑)",))
    assert discord.titles() == ["market", "watch"]
    assert [channel for _, _, channel in _logs(session)] == ["discord", "discord"]
    assert "브리핑 알림: telegram로 보내지 못했습니다" in caplog.text

    # 다시 실행하면 가지 않은 채널에만 간다
    telegram.error = None
    assert alerts.send_briefing(context, Market.KR, DAY, parts, NOW) == JobResult()
    assert telegram.titles() == ["market", "watch"]
    assert len(discord.sent) == 2


def test_send_briefing_resends_only_unsent_message(
    session: Session, context: JobContext, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    telegram, discord = channels
    alerts.send_briefing(context, Market.KR, DAY, _briefing_parts("market"), NOW)

    # 앞선 실행에서 시장 브리핑만 갔다(관심종목 요약에서 실패했거나 그때는 없었다)
    alerts.send_briefing(context, Market.KR, DAY, _briefing_parts("market", "watch"), NOW)

    assert telegram.titles() == discord.titles() == ["market", "watch"]


def test_send_briefing_without_channels_does_nothing(
    session: Session, context: JobContext, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    unset = FakeNotifier("telegram", available=False)
    _register(monkeypatch, config, unset)

    result = alerts.send_briefing(context, Market.KR, DAY, _briefing_parts("market"), NOW)

    assert result == JobResult()
    assert unset.sent == [] and _logs(session) == []


# --- 채널 없음, 시험 발송 ---


def test_send_without_channels_does_nothing(
    session: Session, context: JobContext, monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    unset = FakeNotifier("telegram", available=False)
    _register(monkeypatch, config, unset)
    _add_move(session, "A", 11_000)
    symbol_id = _add_symbol(session, "B")
    _add_disclosure(session, symbol_id, "one", NOW - dt.timedelta(hours=1), source="dart")

    assert alerts.send_moves(context, Market.KR, NOW) == ()
    assert alerts.send_disclosures(context, Market.KR, NOW) == ()
    assert (
        alerts.send_format_changes(context, "국내 수집", [FormatChange("kiwoom", "원인")], NOW)
        == ()
    )
    assert alerts.send_trial(session, NOW) == []

    assert unset.sent == []
    assert _logs(session) == []


def test_send_trial_reports_each_channel_without_log(
    session: Session, channels: tuple[FakeNotifier, FakeNotifier]
) -> None:
    telegram, discord = channels
    discord.error = AuthError("discord", "send", "웹훅을 찾을 수 없습니다")

    results = alerts.send_trial(session, NOW)

    assert results == [
        alerts.TrialResult("telegram"),
        alerts.TrialResult("discord", ErrorKind.AUTH, "웹훅을 찾을 수 없습니다"),
    ]
    assert [result.ok for result in results] == [True, False]
    assert telegram.titles() == ["🧪 alpha-desk 알림 시험"]
    assert telegram.sent[0].sections[0].lines == ("보낸 시각 2026-12-24 18:00",)
    assert _logs(session) == []


# --- 조회 ---


def test_recent_alerts_returns_latest_first(session: Session) -> None:
    for index in range(3):
        session.add(
            models.AlertLog(
                kind=AlertKind.MOVE,
                dedup_key=f"KR:A:{index}",
                channel="telegram",
                title=f"제목 {index}",
                sent_at=NOW + dt.timedelta(minutes=index),
            )
        )
    session.commit()

    assert [row.title for row in queries.recent_alerts(session)] == ["제목 2", "제목 1", "제목 0"]
    assert [row.title for row in queries.recent_alerts(session, limit=2)] == ["제목 2", "제목 1"]
