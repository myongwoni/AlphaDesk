"""이벤트 수집. 이벤트 명세(DG08) 1절·3절과 DB 명세(DG02) 3.5절·5절을 따른다.

지표 발표일은 발표마다 정해진 어댑터(`bls`, `bea`, `fred`)에서 받고, 만기일처럼 날짜가 규칙으로
정해지는 이벤트는 여기서 계산한다. 미국 관심종목의 실적 발표일은 `finnhub`에서 종목마다 받는다.
직접 등록한 이벤트(`manual`)는 건드리지 않는다.
"""

import calendar
import datetime as dt
import logging
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from alpha_desk import domain, models, routing, settings
from alpha_desk.adapters.finnhub import HOUR_NOTES
from alpha_desk.collectors import (
    KST,
    JobContext,
    JobResult,
    blocked_result,
    blocks_adapter,
    format_changes_from,
    merge_results,
    watch_stock_ids,
)
from alpha_desk.domain import (
    AdapterError,
    ErrorKind,
    EventCategory,
    FormatChangedError,
    Importance,
    Market,
    Region,
)
from alpha_desk.ports import EventSource, ReleaseSource

logger = logging.getLogger(__name__)

HORIZON_DAYS = 90  # 오늘부터 이만큼 뒤까지의 일정을 맞춘다
RULE_SOURCE = "rule"  # 규칙으로 계산한 이벤트의 `source`
MANUAL_SOURCE = "manual"  # 직접 등록한 이벤트의 `source`
EARNINGS_SOURCE = "finnhub"  # 실적 발표일을 주는 어댑터이자 그 이벤트의 `source`
EARNINGS_NOTES = frozenset(HOUR_NOTES.values())  # 어댑터가 적는 발표 시점 메모
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")  # `date.weekday()`의 순서
QUARTER_END_MONTHS = (3, 6, 9, 12)
# 어댑터가 적는 발표 시각 메모의 꼴(`adapters/releases.py`). 글자 전체가 이 꼴이어야 한다
COLLECTED_NOTE_PATTERN = re.compile(r"한국시간 (다음 날 )?\d\d:\d\d")
RELEASES_KEY = "event.releases"
RULES_KEY = "event.rules"


@dataclass(frozen=True, slots=True)
class _Release:
    """설정 `event.releases`의 발표 하나에서 저장에 쓰는 부분."""

    key: str
    adapter: str
    title: str
    importance: str
    related: list[str] | None
    note: str | None  # 어댑터가 메모를 주지 않을 때 쓰는 기본 메모


@dataclass(frozen=True, slots=True)
class _Rule:
    """설정 `event.rules`의 규칙 하나. 날짜는 `day`이거나 `nth`번째 `weekday`다."""

    key: str
    title: str
    region: str
    category: str
    importance: str
    related: list[str] | None
    note: str | None
    day: int | None
    nth: int | None
    weekday: int | None  # 월요일이 0이다
    quarter_title: str | None  # 3·6·9·12월에 덮어쓰는 제목과 중요도
    quarter_importance: str | None


@dataclass(frozen=True, slots=True)
class _Planned:
    """이번 실행에서 있어야 하는 자동 이벤트 하나. `key`는 발표나 규칙의 키다.

    실적 발표는 `symbol_id`를 채우고 `key`에 그 종목의 묶음 이름(`_row_key`)을 적는다.
    """

    key: str
    source_id: str
    date: dt.date
    region: str
    category: str
    importance: str
    title: str
    related: list[str] | None
    note: str | None
    default_note: str | None  # 설정의 기본 메모. 이미 있는 메모가 수집이 넣은 것인지 볼 때 쓴다
    symbol_id: int | None = None


def collect(context: JobContext, now: dt.datetime) -> JobResult:
    """오늘(한국 날짜)부터 90일 뒤까지의 자동 이벤트를 맞춘다.

    규칙 이벤트를 먼저 계산해 저장하고, 발표일은 어댑터 하나 단위로, 실적 발표일은 종목 하나
    단위로 받아 커밋한다. 한 어댑터나 한 종목이 실패해도 나머지는 계속한다(실적 발표일은 인증
    오류나 호출 한도 초과면 남은 종목을 부르지 않고 실패 대상으로 남긴다). 건수는 새로 넣었거나
    켜고 끈 이벤트와 날짜나 메모를 바꾼 이벤트의 수다.
    설정값의 모양이 틀리면 `ValueError`로 그 실행을 끝낸다.
    """
    today = now.astimezone(KST).date()
    end = today + dt.timedelta(days=HORIZON_DAYS)
    with context.session_factory() as session:
        raw_releases: Any = settings.get(session, RELEASES_KEY)
        releases = _releases(raw_releases)
        rules = _rules(settings.get(session, RULES_KEY))
    planned = [event for rule in rules for event in _rule_events(rule, today, end)]
    with context.session_factory() as session:
        results = [JobResult(row_count=_sync(session, RULE_SOURCE, planned, today, end))]
        session.commit()
    for name in dict.fromkeys(release.adapter for release in releases):
        own = {release.key: release for release in releases if release.adapter == name}
        results.append(_collect_adapter(context, name, own, raw_releases, today, end))
    results.append(_collect_earnings(context, today, end))
    return merge_results(*results)


def _collect_adapter(
    context: JobContext,
    name: str,
    own: dict[str, _Release],
    raw_releases: list[dict[str, Any]],
    today: dt.date,
    end: dt.date,
) -> JobResult:
    """어댑터 하나의 발표일을 받아 저장하고 커밋한다. 실패하면 그 어댑터를 실패 대상으로 돌려준다.

    실패한 어댑터의 이벤트는 건드리지 않는다(끄지도 않는다).
    """
    adapter = routing.get(name)
    if adapter is None or not hasattr(adapter, "set_releases"):
        # 발표의 `adapter`가 잘못 적힌 경우다. 조용히 넘기면 그 발표가 영영 들어오지 않는다
        logger.warning("이벤트 %s 실패: 지표 발표일을 주는 어댑터가 아닙니다", name)
        return JobResult(failed_targets=(name,), error_kind=ErrorKind.NOT_SUPPORTED)
    if not adapter.available():
        # 키가 없는 어댑터는 미설정으로 두고 건너뛴다(코딩 규칙 5절). 실패로 치지 않는다
        logger.info("이벤트 %s 건너뜀: 설정되지 않았습니다", name)
        return JobResult()
    source = cast(ReleaseSource, adapter)
    try:
        # 실행할 때마다 넘긴다. 관리 화면에서 바꾼 설정이 다음 실행에 반영된다
        source.set_releases(raw_releases)
        received = source.events(today, end)
    except AdapterError as exc:
        return _failure(name, name, exc)
    planned = [event for item in received if (event := _release_event(name, own, item))]
    with context.session_factory() as session:
        row_count = _sync(session, name, planned, today, end)
        session.commit()
    return JobResult(row_count=row_count, adapters=(name,))


def _failure(target: str, name: str, exc: AdapterError) -> JobResult:
    """어댑터 `name`이 낸 오류를 실패 대상 `target`의 결과로 바꾼다."""
    logger.warning("이벤트 %s 실패: %s", target, exc)
    return JobResult(
        failed_targets=(target,),
        adapters=(name,),
        error_kind=exc.kind,
        raw_response=exc.raw_response if isinstance(exc, FormatChangedError) else None,
        format_changes=format_changes_from(exc),
    )


def _release_event(name: str, own: dict[str, _Release], event: domain.Event) -> _Planned | None:
    """어댑터가 준 발표일에 설정의 제목·중요도·관련 지표를 채운다.

    메모는 어댑터가 준 것이 있으면 그것을, 없으면 설정의 기본 메모를 쓴다.
    """
    key = _key(event.source_id)
    release = own.get(key)
    if release is None:
        logger.warning("이벤트 %s: 설정에 없는 발표를 받아 버립니다(%s)", name, event.source_id)
        return None
    return _Planned(
        key=key,
        source_id=event.source_id,
        date=event.date,
        region=event.region,
        category=event.category,
        importance=release.importance,
        title=release.title,
        related=release.related,
        note=event.note or release.note,
        default_note=release.note,
    )


def _key(source_id: str) -> str:
    """`{키}:{날짜}`에서 발표나 규칙의 키."""
    return source_id.rpartition(":")[0]


def _row_key(row: models.Event) -> str:
    """저장된 이벤트가 속한 묶음. 실적 발표는 종목, 그 밖은 발표나 규칙의 키다."""
    return _key(row.source_id) if row.symbol_id is None else _symbol_key(row.symbol_id)


def _symbol_key(symbol_id: int) -> str:
    return f"symbol:{symbol_id}"


# --- 실적 발표일 ---


def _collect_earnings(context: JobContext, today: dt.date, end: dt.date) -> JobResult:
    """켜진 미국 관심종목(주식)의 실적 발표일을 종목 하나 단위로 받아 커밋한다.

    `finnhub`가 등록되지 않았거나 설정되지 않았으면 건너뛴다. 대상이 아니게 된 종목(관심종목에서
    빠졌거나 꺼진 종목)의 오늘 이후 이벤트는 끈다. 다시 대상이 되면 `_sync`가 켠다.
    """
    adapter = routing.get(EARNINGS_SOURCE)
    if adapter is None or not adapter.available():
        logger.info("이벤트 %s 건너뜀: 설정되지 않았습니다", EARNINGS_SOURCE)
        return JobResult()
    source = cast(EventSource, adapter)
    with context.session_factory() as session:
        symbol_ids = watch_stock_ids(session, Market.US)
        dropped = session.scalars(
            select(models.Event).where(
                models.Event.source == EARNINGS_SOURCE,
                models.Event.is_active,
                models.Event.date >= today,
                models.Event.symbol_id.not_in(symbol_ids),
            )
        ).all()
        for row in dropped:
            row.is_active = False  # `disabled_by_user`는 그대로 둔다
        session.commit()
    results = [JobResult(row_count=len(dropped))]
    for index, symbol_id in enumerate(symbol_ids):
        with context.session_factory() as session:
            result, blocked = _collect_symbol_earnings(session, source, symbol_id, today, end)
            results.append(result)
            if blocked:
                logger.warning(
                    "이벤트 %s: 인증 오류나 한도 초과로 남은 종목을 건너뜁니다", EARNINGS_SOURCE
                )
                results.append(blocked_result(session, symbol_ids[index + 1 :]))
                break
    return merge_results(*results)


def _collect_symbol_earnings(
    session: Session, source: EventSource, symbol_id: int, today: dt.date, end: dt.date
) -> tuple[JobResult, bool]:
    """종목 하나의 실적 발표일을 받아 저장하고 커밋한다. 실패하면 그 종목을 실패 대상으로 돌려준다.

    둘째 값은 그 실패가 같은 어댑터를 더 불러도 소용없는 것(`blocks_adapter`)인지다.
    어댑터에는 제공자 코드(`symbol_code`, 없으면 공통 코드)를 넘기고, 받은 `source_id`와 제목의
    그 코드를 공통 코드와 종목 이름으로 바꾼다(`AAPL:2027:1`, `Apple Inc. 실적 발표 (FY2027 Q1)`).
    """
    symbol = session.get_one(models.Symbol, symbol_id)
    provider_code = session.get(models.SymbolCode, (symbol.id, EARNINGS_SOURCE))
    code = provider_code.code if provider_code else symbol.code
    try:
        received = source.events(today, end, [code])
    except AdapterError as exc:
        result = _failure(f"{symbol.market}:{symbol.code}", EARNINGS_SOURCE, exc)
        return result, blocks_adapter(exc)
    planned = [
        _Planned(
            key=_symbol_key(symbol.id),
            source_id=symbol.code + event.source_id.removeprefix(code),
            date=event.date,
            region=event.region,
            category=event.category,
            importance=Importance.HIGH,
            title=symbol.name + event.title.removeprefix(code),
            related=None,
            note=event.note,
            default_note=None,
            symbol_id=symbol.id,
        )
        for event in received
    ]
    row_count = _sync(session, EARNINGS_SOURCE, planned, today, end)
    session.commit()
    return JobResult(row_count=row_count, adapters=(EARNINGS_SOURCE,)), False


# --- 저장 ---


def _sync(
    session: Session, source: str, planned: Iterable[_Planned], today: dt.date, end: dt.date
) -> int:
    """그 출처의 자동 이벤트를 받은 목록에 맞추고 바뀐 건수를 돌려준다. 커밋하지 않는다.

    - 없는 이벤트는 넣는다. 이미 있는 이벤트는 켜고 끄기, 날짜, 발표 시각 메모만 다룬다.
      제목·중요도·관련 지표는 사용자가 관리 화면에서 고쳤을 수 있어 건드리지 않는다.
    - 메모는 수집이 넣은 것일 때만 새 메모로 바꾼다(발표 시각 변경, `_refresh_note`). 그 밖의
      글자는 사용자가 적은 것으로 보고 둔다. 새 메모가 없으면 지우지 않는다(실적 발표는 비운다).
    - 수집이 꺼 둔 이벤트가 다시 목록에 나오면 켠다. 사용자가 끈 이벤트는 켜지 않는다.
    - 같은 날짜·같은 제목의 직접 등록 이벤트가 켜져 있으면 자동 이벤트를 만들지 않고, 이미 있으면
      끈다.
    - 끄기(발표 연기): 키(발표, 규칙)마다 받은 날짜가 하나 이상일 때만, 끄는 범위 안의 켜진
      이벤트 가운데 받은 목록에 없는 것을 끈다. 받은 날짜가 없는 키의 이벤트는 건드리지 않는다.
      출처가 앞날 일정을 아직 올리지 않았을 뿐일 수 있고, 설정에서 지운 규칙도 여기에 든다.
    - 발표의 끄는 범위는 `today`부터 "받은 날짜의 가장 늦은 날이 속한 해의 12월 31일"과 `end`
      가운데 이른 날까지다. 어댑터에 `today`부터 요청했으므로 가장 가까운 발표가 미뤄져도,
      가장 먼 발표가 당겨져도 옛 날짜가 범위에 든다. 해로 끊는 까닭은 출처가 기간의 일부만 줄 수
      있어서다. 다음 해 일정이 아직 공개되지 않아(BLS의 404) 올해분만 받았다면 다음 해의 이벤트는
      받은 목록에 없어도 끄지 않는다.
    - 규칙 이벤트는 날짜를 여기서 계산하므로 수집 기간 전체(`today`~`end`)에서 끈다. 규칙을
      바꾸면 새 날짜보다 앞선 옛 날짜도 꺼진다.
    - 실적 발표는 `source_id`에 날짜가 없다(`코드:회계연도:분기`). 날짜가 바뀌면 같은 이벤트의
      날짜를 고친다. 묶음은 종목이고, 끄는 범위는 `today` 이후 전부다.
    """
    by_key: dict[str, dict[str, _Planned]] = {}
    for item in planned:
        if today <= item.date <= end:  # 같은 `source_id`가 두 번 오면 뒤의 것을 쓴다
            by_key.setdefault(item.key, {})[item.source_id] = item
    if not by_key:
        return 0
    rows = session.scalars(select(models.Event).where(models.Event.source == source)).all()
    by_id = {row.source_id: row for row in rows}
    manual = {
        (date, title)
        for date, title in session.execute(
            select(models.Event.date, models.Event.title).where(
                models.Event.source == MANUAL_SOURCE,
                models.Event.is_active,
                models.Event.date >= today,
                models.Event.date <= end,
            )
        )
    }
    changed = 0
    for key, items in by_key.items():
        for source_id, item in items.items():
            row = by_id.get(source_id)
            # 겹치는지는 화면에 보이는 제목으로 본다(이미 있는 이벤트는 고쳐진 제목일 수 있다)
            title = item.title if row is None else row.title
            if row is not None and row.date != item.date:  # 실적 발표일이 바뀌었다
                row.date = item.date
                changed += 1
            if (item.date, title) in manual:
                if row is not None and row.is_active:
                    row.is_active = False
                    changed += 1
            elif row is None:
                session.add(_new_row(source, item))
                changed += 1
            elif not row.is_active and not row.disabled_by_user:
                row.is_active = True
                changed += 1
            if row is not None and _refresh_note(row, item.note, item.default_note):
                changed += 1
        last = end
        if source == EARNINGS_SOURCE:
            last = dt.date.max
        elif source != RULE_SOURCE:
            last_year = max(item.date for item in items.values()).year
            last = min(end, dt.date(last_year, 12, 31))
        for row in rows:
            if (
                row.is_active
                and today <= row.date <= last
                and row.source_id not in items
                and _row_key(row) == key
            ):
                # `disabled_by_user`는 그대로 둔다. 다음에 목록에 다시 나오면 켠다
                row.is_active = False
                changed += 1
    return changed


def _refresh_note(row: models.Event, note: str | None, default_note: str | None) -> bool:
    """이미 있는 이벤트의 메모를 새 메모로 바꾼다. 바꿨으면 참이다.

    수집이 마지막으로 넣은 메모를 따로 적어 두지 않는다. 메모가 비었거나 수집이 넣는 꼴일 때만
    수집이 넣은 것으로 본다. 실적 발표(`finnhub`)는 발표 시점의 세 문구(`장 마감 뒤`), 그 밖의
    출처는 글자 전체가 어댑터의 발표 시각 꼴(`한국시간 22:30`, `한국시간 다음 날 00:00`)이거나
    설정의 기본 메모와 같은 것이다. 사용자가 앞이나 뒤에 글을 덧붙인 메모는 바꾸지 않는다.
    새 메모가 없으면 지우지 않는다. 실적 발표만 예외로, 발표 시점이 빈 값으로 바뀌면 비운다.
    """
    earnings = row.source == EARNINGS_SOURCE
    if earnings:
        by_collector = not row.note or row.note in EARNINGS_NOTES
    else:
        by_collector = (
            not row.note
            or COLLECTED_NOTE_PATTERN.fullmatch(row.note) is not None
            or row.note == default_note
        )
    if not by_collector or (note or None) == (row.note or None) or not (note or earnings):
        return False
    row.note = note or None
    return True


def disable_overlapped(session: Session, title: str, dates: Collection[dt.date]) -> int:
    """직접 등록한 이벤트와 같은 날짜·같은 제목의 켜진 자동 이벤트를 끄고 그 수를 돌려준다.

    관리 화면이 직접 등록한 바로 뒤에 쓴다. 다음 수집까지 같은 이벤트가 두 줄로 보이지 않게
    한다. `_sync`와 같은 규칙이며 `disabled_by_user`는 그대로 둔다(직접 등록을 끄면 수집이 다시
    켠다). 커밋하지 않는다.
    """
    rows = session.scalars(
        select(models.Event).where(
            models.Event.source != MANUAL_SOURCE,
            models.Event.is_active,
            models.Event.title == title,
            models.Event.date.in_(dates),
        )
    ).all()
    for row in rows:
        row.is_active = False
    return len(rows)


def _new_row(source: str, item: _Planned) -> models.Event:
    return models.Event(
        source=source,
        source_id=item.source_id,
        date=item.date,
        region=item.region,
        category=item.category,
        importance=item.importance,
        title=item.title,
        related=item.related,
        note=item.note,
        symbol_id=item.symbol_id,
    )


# --- 규칙 ---


def _rule_events(rule: _Rule, start: dt.date, end: dt.date) -> list[_Planned]:
    """기간에 걸친 모든 달에서 규칙의 날짜를 계산한다. 휴일은 보지 않는다.

    그 달에 없는 날(31일, 다섯째 금요일)은 건너뛴다. 날짜는 그 지역의 현지 날짜다.
    """
    found = []
    for index in range(start.year * 12 + start.month - 1, end.year * 12 + end.month):
        year, month = index // 12, index % 12 + 1
        day = _rule_day(rule, year, month)
        if day is None or not start <= (date := dt.date(year, month, day)) <= end:
            continue
        quarter_end = month in QUARTER_END_MONTHS
        found.append(
            _Planned(
                key=rule.key,
                source_id=f"{rule.key}:{date.isoformat()}",
                date=date,
                region=rule.region,
                category=rule.category,
                importance=(quarter_end and rule.quarter_importance) or rule.importance,
                title=(quarter_end and rule.quarter_title) or rule.title,
                related=rule.related,
                note=rule.note,
                default_note=rule.note,
            )
        )
    return found


def _rule_day(rule: _Rule, year: int, month: int) -> int | None:
    """그 달에서 규칙이 가리키는 날. 그 달에 없으면 `None`이다."""
    first_weekday, days = calendar.monthrange(year, month)
    if rule.day is not None:
        day = rule.day
    else:
        assert rule.nth is not None and rule.weekday is not None  # `_rules`가 확인했다
        day = 1 + (rule.weekday - first_weekday) % 7 + 7 * (rule.nth - 1)
    return day if day <= days else None


# --- 설정 확인 ---
# 모양이 다르면 `ValueError`로 그 실행을 끝낸다. 그대로 쓰면 이벤트가 조용히 빠지거나 화면이
# 읽지 못하는 값이 저장된다.


def _releases(value: Any) -> list[_Release]:
    """설정 `event.releases`를 확인해 돌려준다."""
    found = []
    for item in _items(RELEASES_KEY, value):
        _text(RELEASES_KEY, item, "source_code")  # 어댑터가 쓴다. 여기서는 있는지만 본다
        found.append(
            _Release(
                key=_text(RELEASES_KEY, item, "key"),
                adapter=_text(RELEASES_KEY, item, "adapter"),
                title=_text(RELEASES_KEY, item, "title"),
                importance=_choice(RELEASES_KEY, item, "importance", Importance),
                related=_related(RELEASES_KEY, item),
                note=_note(RELEASES_KEY, item),
            )
        )
    _unique_keys(RELEASES_KEY, [release.key for release in found])
    return found


def _rules(value: Any) -> list[_Rule]:
    """설정 `event.rules`를 확인해 돌려준다."""
    found = []
    for item in _items(RULES_KEY, value):
        key = _text(RULES_KEY, item, "key")
        has_day, has_nth = "day" in item, "nth" in item or "weekday" in item
        if has_day == has_nth:
            raise ValueError(
                f"설정 {RULES_KEY}의 {key}에는 day 또는 nth와 weekday 가운데 하나만 적어야 합니다"
            )
        weekday = item.get("weekday")
        if has_nth and weekday not in WEEKDAYS:
            raise ValueError(
                f"설정 {RULES_KEY}의 {key}의 weekday는 {', '.join(WEEKDAYS)} 가운데 하나여야 "
                f"합니다: {weekday!r}"
            )
        quarter_end = item.get("quarter_end", {})
        if not isinstance(quarter_end, dict) or not set(quarter_end) <= {"title", "importance"}:
            raise ValueError(
                f"설정 {RULES_KEY}의 {key}의 quarter_end는 title과 importance만 담은 객체여야 "
                f"합니다: {quarter_end!r}"
            )
        found.append(
            _Rule(
                key=key,
                title=_text(RULES_KEY, item, "title"),
                region=_choice(RULES_KEY, item, "region", Region),
                category=_choice(RULES_KEY, item, "category", EventCategory),
                importance=_choice(RULES_KEY, item, "importance", Importance),
                related=_related(RULES_KEY, item),
                note=_note(RULES_KEY, item),
                day=_number(item, "day", 31) if has_day else None,
                nth=_number(item, "nth", 5) if has_nth else None,
                weekday=WEEKDAYS.index(weekday) if has_nth else None,
                quarter_title=(
                    _text(RULES_KEY, quarter_end, "title") if "title" in quarter_end else None
                ),
                quarter_importance=(
                    _choice(RULES_KEY, quarter_end, "importance", Importance)
                    if "importance" in quarter_end
                    else None
                ),
            )
        )
    _unique_keys(RULES_KEY, [rule.key for rule in found])
    return found


def _items(setting: str, value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"설정 {setting}는 객체의 목록이어야 합니다: {value!r}")
    return value


def _unique_keys(setting: str, keys: list[str]) -> None:
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        raise ValueError(f"설정 {setting}에 같은 key가 두 번 있습니다: {', '.join(repeated)}")


def _text(setting: str, item: Mapping[str, Any], field: str) -> str:
    value = item.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"설정 {setting}의 {field}는 빈 값이 아닌 문자열이어야 합니다: {item!r}")
    return value.strip()


def _choice(setting: str, item: Mapping[str, Any], field: str, choices: type[StrEnum]) -> str:
    value = item.get(field)
    allowed = [choice.value for choice in choices]
    if value not in allowed:
        raise ValueError(
            f"설정 {setting}의 {field}는 {', '.join(allowed)} 가운데 하나여야 합니다: {item!r}"
        )
    return value


def _related(setting: str, item: Mapping[str, Any]) -> list[str] | None:
    """관련 지표의 코드 목록. 비어 있으면 `None`이다(DB에 NULL로 둔다)."""
    value = item.get("related") or []
    if not isinstance(value, list) or not all(isinstance(code, str) and code for code in value):
        raise ValueError(f"설정 {setting}의 related는 지표 코드의 목록이어야 합니다: {item!r}")
    return list(value) or None


def _note(setting: str, item: Mapping[str, Any]) -> str | None:
    value = item.get("note")
    if value is not None and not isinstance(value, str):
        raise ValueError(f"설정 {setting}의 note는 문자열이거나 비어 있어야 합니다: {item!r}")
    return value or None


def _number(item: Mapping[str, Any], field: str, maximum: int) -> int:
    value = item.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(
            f"설정 {RULES_KEY}의 {field}는 1에서 {maximum} 사이의 정수여야 합니다: {item!r}"
        )
    return value
