"""지표 발표일 어댑터(`bls`, `bea`, `fred`)가 함께 쓰는 부분. 이벤트 명세(DG08) 3절을 따른다.

설정 `event.releases`에서 자기 몫을 고르는 일과 발표일을 `Event`로 바꾸는 일이다.
"""

import datetime as dt
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from alpha_desk.domain import Event, EventCategory, Region

EASTERN = ZoneInfo("America/New_York")  # 미국 지표의 발표 시각과 현지 날짜
SEOUL = ZoneInfo("Asia/Seoul")

_FIELDS = ("key", "title", "source_code")


@dataclass(frozen=True, slots=True)
class Release:
    """설정 `event.releases`의 발표 하나에서 어댑터가 쓰는 부분."""

    key: str
    title: str
    source_code: str  # 출처가 쓰는 발표 이름이나 번호


def own_releases(adapter: str, releases: Iterable[Mapping[str, Any]]) -> tuple[Release, ...]:
    """설정의 발표 목록에서 이 어댑터 몫만 고른다. `adapter` 항목이 없는 발표는 자기 몫으로 본다.

    자기 몫의 발표에 `key`, `title`, `source_code` 가운데 빈 것이 있으면 `ValueError`를 낸다.
    공백은 정리한다(화면의 발표 이름과 글자 전체를 견주기 때문이다).
    """
    found = []
    for item in releases:
        if not isinstance(item, Mapping):
            raise ValueError(f"event.releases의 발표는 객체여야 합니다: {item!r}")
        if item.get("adapter", adapter) != adapter:
            continue
        values = []
        for field in _FIELDS:
            value = item.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"event.releases의 {adapter} 발표에 {field} 값이 없습니다")
            values.append(" ".join(value.split()))
        found.append(Release(*values))
    return tuple(found)


def dated_events(
    days: Iterable[tuple[Release, dt.date, str | None]], start: dt.date, end: dt.date
) -> list[Event]:
    """(발표, 현지 날짜, 메모)를 기간 안의 이벤트로 바꾼다.

    날짜, `source_id` 오름차순이며 중복이 없다.
    """
    found: dict[str, Event] = {}
    for release, day, note in days:
        if start <= day <= end:
            source_id = f"{release.key}:{day.isoformat()}"
            found[source_id] = Event(
                source_id=source_id,
                date=day,
                region=Region.US,
                category=EventCategory.DATA,
                title=release.title,
                note=note,
            )
    return sorted(found.values(), key=lambda event: (event.date, event.source_id))


def release_events(
    times: Iterable[tuple[Release, dt.datetime]], start: dt.date, end: dt.date
) -> list[Event]:
    """발표 시각을 기간 안의 이벤트로 바꾼다.

    `date`는 미국 동부의 현지 날짜다. 메모에는 한국시간을 적는다.
    """
    days = ((release, when.astimezone(EASTERN).date(), _note(when)) for release, when in times)
    return dated_events(days, start, end)


def _note(when: dt.datetime) -> str:
    """발표 시각의 메모. 한국 날짜가 이벤트의 날짜(미국 동부)보다 뒤면 `다음 날`을 붙인다."""
    local = when.astimezone(SEOUL)
    next_day = "다음 날 " if local.date() > when.astimezone(EASTERN).date() else ""
    return f"한국시간 {next_day}{local:%H:%M}"
