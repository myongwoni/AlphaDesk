"""알림 판정, 중복 방지, 발송. 메시지 명세(DG05) 1.4절·3절, DB 명세(DG02) 3.6절을 따른다.

작업(`scheduler.py`)이 수집 뒤에, 관리 화면이 시험 발송에서 부른다. 수집기 안에서는 부르지 않는다.
발송 함수는 수집 작업을 실패로 만들지 않도록 어댑터 오류만 잡아, 수집 이력에 덧붙일 문구로 돌려준다.
"""

import datetime as dt
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import cast
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from alpha_desk import messages, queries, routing, settings
from alpha_desk.collectors import FormatChange, JobContext, JobResult
from alpha_desk.domain import AdapterError, AlertKind, ErrorKind, Market, Message, SymbolKind
from alpha_desk.models import AlertLog, Disclosure, Symbol
from alpha_desk.ports import Adapter, Notifier

logger = logging.getLogger(__name__)

# 로그와 실패 문구에 적는 알림 이름
KIND_LABELS = {
    AlertKind.DISCLOSURE: "공시",
    AlertKind.MOVE: "급등락",
    AlertKind.BRIEFING: "브리핑",
    AlertKind.FORMAT_CHANGED: "형식 변경",
}
FAILURE_PREFIX = "알림 실패: "
ONE_DAY = dt.timedelta(days=1)
# 정규장의 (시간대, 여는 시각, 닫는 시각). 이 사이에는 일봉이 장중 값이라 급등락을 판정하지 않는다
MARKET_HOURS = {
    Market.KR: (messages.KST, dt.time(9, 0), dt.time(15, 30)),
    Market.US: (ZoneInfo("America/New_York"), dt.time(9, 30), dt.time(16, 0)),
}

# 메시지 하나와 그 메시지가 보내지면 기록할 키들
type Batch = tuple[Message, list[str]]


@dataclass(frozen=True)
class TrialResult:
    """시험 발송의 채널 하나의 결과. 성공이면 오류 종류와 원인이 없다."""

    channel: str  # 어댑터 이름
    error_kind: ErrorKind | None = None
    cause: str | None = None  # 어댑터가 비밀값을 가려 만든 원인 문구

    @property
    def ok(self) -> bool:
        return self.error_kind is None


# --- 공용 발송 ---


def _unsent(session: Session, kind: AlertKind, channel: str, keys: Sequence[str]) -> list[str]:
    """`keys` 가운데 그 채널의 발송 기록에 없는 것. 받은 순서를 지킨다."""
    sent = set(
        session.scalars(
            select(AlertLog.dedup_key).where(
                AlertLog.kind == kind, AlertLog.channel == channel, AlertLog.dedup_key.in_(keys)
            )
        )
    )
    return [key for key in keys if key not in sent]


def _dispatch(
    context: JobContext,
    channels: Sequence[Adapter],
    kind: AlertKind,
    keys: Sequence[str],
    build: Callable[[list[str]], list[Batch]],
    now: dt.datetime,
) -> tuple[str, ...]:
    """`_failed_channels`로 보내고, 수집 이력에 덧붙일 실패 문구를 돌려준다."""
    return _failure_notes(kind, _failed_channels(context, channels, kind, keys, build, now))


def _failure_notes(kind: AlertKind, channels: Sequence[str]) -> tuple[str, ...]:
    """보내지 못한 채널마다 `알림 실패: telegram(공시)` 한 줄."""
    return tuple(f"{FAILURE_PREFIX}{name}({KIND_LABELS[kind]})" for name in channels)


def _failed_channels(
    context: JobContext,
    channels: Sequence[Adapter],
    kind: AlertKind,
    keys: Sequence[str],
    build: Callable[[list[str]], list[Batch]],
    now: dt.datetime,
) -> list[str]:
    """채널마다 기록에 없는 키만 추려 메시지를 만들어 보내고 기록한다. 실패한 채널 이름을 돌려준다.

    `build`는 남은 키(받은 순서)로 보낼 메시지와 그 메시지의 키들을 만든다.
    한 채널이 실패하면 그 채널의 남은 메시지는 보내지 않고 다음 채널로 넘어간다. 실패한 메시지는
    기록하지 않아 다음 실행에서 다시 보낸다. 발송이 오래 걸릴 수 있어(한도 초과 뒤 기다림)
    보내는 동안에는 세션을 열어 두지 않는다.
    """
    failed: list[str] = []
    if not keys:
        return failed
    for channel in channels:
        with context.session_factory() as session:
            remaining = _unsent(session, kind, channel.name, keys)
        try:
            for message, message_keys in build(remaining):
                # 알림 채널로 등록된 어댑터는 `send`를 구현한다
                cast(Notifier, channel).send(message)
                with context.session_factory() as session:
                    _record(session, kind, channel.name, message.title, message_keys, now)
        except AdapterError as exc:
            # 메시지 본문은 적지 않는다. 오류 문구는 어댑터가 비밀값을 가려 만든 것이다
            logger.warning(
                "%s 알림: %s로 보내지 못했습니다(%s)", KIND_LABELS[kind], channel.name, exc
            )
            failed.append(channel.name)
        except SQLAlchemyError as exc:
            # 보냈지만 기록하지 못했다. 다음 실행에서 다시 보내게 되므로 실패로 알리고,
            # 다른 채널은 막지 않는다. 오류 문구에는 SQL의 값(제목)이 들어 있어 종류만 적는다
            logger.warning(
                "%s 알림: %s의 발송 기록을 남기지 못했습니다(%s)",
                KIND_LABELS[kind],
                channel.name,
                type(exc).__name__,
            )
            failed.append(channel.name)
    return failed


def _record(
    session: Session,
    kind: AlertKind,
    channel: str,
    title: str,
    keys: Sequence[str],
    now: dt.datetime,
) -> None:
    """보낸 메시지의 키들을 발송 기록에 남긴다. 이미 기록된 키는 건너뛴다.

    같은 키가 먼저 기록돼 있어도(동시에 돈 다른 실행) 묶음의 나머지 키는 기록된다.
    """
    rows = [
        {"kind": kind, "dedup_key": key, "channel": channel, "title": title, "sent_at": now}
        for key in keys
    ]
    session.execute(insert(AlertLog).on_conflict_do_nothing(), rows)
    session.commit()


# --- 공시 ---


def _received_at(filed_at: dt.datetime) -> dt.datetime:
    """알림 기준으로 쓰는 접수 시각. 한국시간 0시 정각이면(날짜만 주는 출처) 그날의 끝이다.

    저녁에 접수된 공시가 다음 날 아침 수집에서 기준을 넘겨 빠지지 않게 한다.
    """
    if messages.to_kst(filed_at).time() == dt.time(0, 0):
        return filed_at + ONE_DAY
    return filed_at


def _disclosure_alerts(
    session: Session, market: Market, now: dt.datetime
) -> dict[str, messages.DisclosureAlert]:
    """알릴 공시를 키(`출처:접수번호`)별로 돌려준다. 접수순이다.

    한 회사의 두 종목에 저장된 같은 공시는 먼저 나온 종목의 것만 남긴다.
    """
    max_age = dt.timedelta(hours=settings.get(session, "alert.disclosure_max_age_hours"))
    rows = session.execute(
        select(Disclosure, Symbol)
        .join(Symbol, Symbol.id == Disclosure.symbol_id)
        .where(
            Symbol.market == market,
            Symbol.kind == SymbolKind.STOCK,
            Symbol.is_watch & Symbol.is_active,
            # 날짜만 있는 공시는 접수 시각을 하루 늦춰 보므로 하루 더 앞에서부터 읽는다
            Disclosure.filed_at >= now - max_age - ONE_DAY,
        )
        .order_by(Disclosure.filed_at, Disclosure.id)
    )
    alerts: dict[str, messages.DisclosureAlert] = {}
    for disclosure, symbol in rows:
        if now - _received_at(disclosure.filed_at) > max_age:
            continue
        alerts.setdefault(
            f"{disclosure.source}:{disclosure.source_id}",
            messages.DisclosureAlert(
                name=symbol.name,
                code=symbol.code,
                title=disclosure.title,
                form_type=disclosure.form_type,
                filed_at=disclosure.filed_at,
                url=disclosure.url,
            ),
        )
    return alerts


def send_disclosures(context: JobContext, market: Market, now: dt.datetime) -> tuple[str, ...]:
    """그 시장의 관심종목(주식)의 최근 공시를 1건에 메시지 1개로 알린다. 실패 문구를 돌려준다.

    이번 실행에서 새로 저장했는지는 보지 않고, 접수 뒤 `alert.disclosure_max_age_hours` 이내이며
    그 채널에 보낸 적이 없는 공시를 보낸다. 설정된 채널이 없으면 아무것도 하지 않는다.
    """
    channels = routing.notifiers()
    if not channels:
        return ()
    with context.session_factory() as session:
        alerts = _disclosure_alerts(session, market, now)

    def build(keys: list[str]) -> list[Batch]:
        return [(messages.disclosure_message(alerts[key]), [key]) for key in keys]

    return _dispatch(context, channels, AlertKind.DISCLOSURE, list(alerts), build, now)


# --- 급등락 ---


def is_market_open(market: Market, now: dt.datetime) -> bool:
    """그 시장의 정규장이 열려 있는 시각인지. 평일의 여는 시각 이상, 닫는 시각 미만이다.

    휴장일은 구분하지 않는다. 미국은 현지 시간대로 보므로 서머타임이 반영된다.
    """
    if now.tzinfo is None:
        raise ValueError("시간대가 없는 시각으로는 장중인지 알 수 없습니다")
    zone, opens, closes = MARKET_HOURS[market]
    local = now.astimezone(zone)
    return local.weekday() < 5 and opens <= local.time() < closes


def is_big_move(change_pct: float | None, move_pct: float) -> bool:
    """등락률이 급등락 알림 기준 이상인지. 소수 둘째 자리로 반올림한 값(적는 값)으로 견준다.

    등락률이 없으면 거짓이다.
    """
    if change_pct is None:
        return False
    return abs(messages.round_half_up(change_pct, 2)) >= Decimal(str(move_pct))


def big_moves(
    watch: Sequence[queries.Quote], indices: Sequence[queries.Quote], move_pct: float
) -> tuple[dt.date | None, list[queries.Quote]]:
    """기준일과, 관심종목 시세(`watch`) 가운데 기준일에 급등락한 것. 일봉이 없으면 날짜가 없다.

    기준일은 그 시장의 지수와 켜진 관심종목의 최신 일봉 날짜 가운데 가장 늦은 날이다.
    최신 일봉이 그보다 앞선 종목은 판정하지 않는다(누락 보충으로 채운 지난 날짜).
    알림과 대시보드의 줄 강조가 함께 쓴다.
    """
    day = max((quote.date for quote in [*watch, *indices] if quote.date is not None), default=None)
    moved = [
        quote
        for quote in watch
        if quote.date == day and quote.close is not None and is_big_move(quote.change_pct, move_pct)
    ]
    return day, moved


def _moves(session: Session, market: Market) -> tuple[dt.date | None, dict[str, messages.MoveRow]]:
    """기준일과, 알릴 종목의 표 줄을 키(`시장:코드:날짜`)별로 돌려준다."""
    move_pct = settings.get(session, "alert.move_pct")
    watch = queries.quotes(session, queries.watchlist(session, market))
    indices = queries.quotes(session, queries.indices(session, market))
    day, moved = big_moves(watch, indices, move_pct)
    rows: dict[str, messages.MoveRow] = {}
    for quote in moved:
        symbol = quote.symbol
        # `big_moves`가 종가와 등락률이 있는 것만 고른다
        rows[f"{market}:{symbol.code}:{day:%Y-%m-%d}"] = messages.MoveRow(
            name=symbol.name,
            change_pct=cast(float, quote.change_pct),
            close=cast(float, quote.close),
            currency=symbol.currency,
            volume_ratio=quote.volume_ratio,
        )
    return day, rows


def send_moves(context: JobContext, market: Market, now: dt.datetime) -> tuple[str, ...]:
    """그 시장의 관심종목 가운데 기준일에 급등락한 종목을 한 메시지로 알린다. 실패 문구를 돌려준다.

    종목마다 하루 한 번이다. 채널마다 그 채널에 보낸 적이 없는 종목만 묶는다.
    설정된 채널이 없으면 아무것도 하지 않는다. 장중(`now`가 그 시장이 열려 있는 시각)에는
    어떤 경로로 불려도 판정하지 않는다. 장중 값으로 알리면 그날 종가로는 다시 알리지 못한다.
    """
    channels = routing.notifiers()
    if not channels:
        return ()
    if is_market_open(market, now):
        logger.info("급등락 알림: %s 장중이라 판정하지 않습니다", messages.MARKET_LABELS[market])
        return ()
    with context.session_factory() as session:
        day, rows = _moves(session, market)
        table_emoji: bool = settings.get(session, "alert.table_emoji")
    if day is None:
        return ()

    def build(keys: list[str]) -> list[Batch]:
        if not keys:
            return []
        picked = [rows[key] for key in keys]
        return [(messages.move_message(market, day, picked, table_emoji=table_emoji), keys)]

    return _dispatch(context, channels, AlertKind.MOVE, list(rows), build, now)


# --- 형식 변경 ---


def send_format_changes(
    context: JobContext, job_label: str, changes: Sequence[FormatChange], now: dt.datetime
) -> tuple[str, ...]:
    """작업이 겪은 형식 변경을 어댑터마다 메시지 1개로 알린다. 실패 문구를 돌려준다.

    `job_label`은 작업 표의 이름(`Job.label`)이다. 같은 어댑터의 같은 작업은 원인이 달라도
    한국 날짜로 하루에 한 번만 알리며, 같은 어댑터의 변경이 여럿이면 첫 것의 원인을 적는다.
    알림 어댑터가 낸 것은 알리지 않는다(알림 실패를 다시 알림으로 보내지 않는다).
    """
    channels = routing.notifiers()
    if not channels:
        return ()
    day = messages.to_kst(now).date()
    by_key: dict[str, FormatChange] = {}
    for change in changes:
        if change.adapter not in routing.NOTIFIER_NAMES:
            by_key.setdefault(f"{change.adapter}:{job_label}:{day:%Y-%m-%d}", change)

    def build(keys: list[str]) -> list[Batch]:
        return [
            (
                messages.format_changed_message(by_key[key].adapter, job_label, by_key[key].cause),
                [key],
            )
            for key in keys
        ]

    return _dispatch(context, channels, AlertKind.FORMAT_CHANGED, list(by_key), build, now)


# --- 증시 브리핑 ---


def send_briefing(
    context: JobContext,
    market: Market,
    day: dt.date,
    parts: Mapping[str, Message],
    now: dt.datetime,
) -> JobResult:
    """그 날짜의 브리핑 메시지들을 받은 순서로 보낸다. `parts`는 메시지 구분별 메시지다.

    키는 `KR:2026-12-30:market`처럼 시장, 브리핑 날짜, 메시지 구분이고, 채널마다 그 채널에 보낸
    적이 없는 메시지만 보낸다. 다른 알림과 달리 발송 실패가 작업 실패다. 실패한 채널의 이름을
    실패 대상으로 돌려주어, 다시 실행하면 가지 않은 채널과 메시지에만 간다. 설정된 채널이 없으면
    아무것도 하지 않는다.
    """
    channels = routing.notifiers()
    if not channels:
        return JobResult()
    by_key = {f"{market}:{day:%Y-%m-%d}:{part}": message for part, message in parts.items()}

    def build(keys: list[str]) -> list[Batch]:
        return [(by_key[key], [key]) for key in keys]

    kind = AlertKind.BRIEFING
    failed = _failed_channels(context, channels, kind, list(by_key), build, now)
    return JobResult(failed_targets=tuple(failed), notes=_failure_notes(kind, failed))


# --- 시험 발송 ---


def send_trial(session: Session, now: dt.datetime) -> list[TrialResult]:
    """설정된 모든 채널에 시험 메시지를 보내고 채널별 결과를 돌려준다. 발송 기록은 남기지 않는다.

    설정된 채널이 없으면 빈 목록이다.
    """
    channels = routing.notifiers()
    if not channels:
        return []
    message = messages.trial_message(now, table_emoji=settings.get(session, "alert.table_emoji"))
    results: list[TrialResult] = []
    for channel in channels:
        try:
            cast(Notifier, channel).send(message)
        except AdapterError as exc:
            logger.warning("시험 알림: %s로 보내지 못했습니다(%s)", channel.name, exc)
            results.append(TrialResult(channel.name, exc.kind, exc.cause))
        else:
            results.append(TrialResult(channel.name))
    return results
