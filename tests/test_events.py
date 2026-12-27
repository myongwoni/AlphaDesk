import copy
import datetime as dt
import logging
from typing import Any

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from alpha_desk import models, routing, settings
from alpha_desk.collectors import FormatChange, JobContext, JobResult, events
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    ErrorKind,
    Event,
    EventCategory,
    FormatChangedError,
    Region,
    RunStatus,
    TemporaryError,
)
from alpha_desk.scheduler import Scheduler

NOW = dt.datetime(2026, 12, 26, 22, 0, tzinfo=dt.UTC)  # 한국시간 12-27 07:00
TODAY = dt.date(2026, 12, 27)
END = dt.date(2027, 3, 27)  # 90일 뒤
RULE_COUNT = 9  # 초기 규칙 셋이 이 기간(2027년 1~3월)에 만드는 이벤트 수

CPI_JAN, CPI_FEB, CPI_MAR = dt.date(2027, 1, 13), dt.date(2027, 2, 10), dt.date(2027, 3, 10)


class FakeReleaseSource:
    """정해 둔 발표일이나 오류를 돌려주고, 받은 호출을 적어 두는 가짜 어댑터.

    실제 어댑터처럼 넘겨받은 발표 가운데 자기 몫의 것을, 요청한 기간 안에서만 돌려준다.
    """

    def __init__(self, name: str, available: bool = True) -> None:
        self.name = name
        self.items: list[Event] = []
        self.error: Exception | None = None
        self.calls: list[tuple[dt.date, dt.date]] = []
        self.keys: list[str] = []  # 마지막으로 넘겨받은 자기 몫 발표의 키
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        return None

    def set_releases(self, releases: list[dict[str, Any]]) -> None:
        self.keys = [item["key"] for item in releases if item["adapter"] == self.name]

    def events(self, start: dt.date, end: dt.date, symbols: list[str] | None = None) -> list[Event]:
        self.calls.append((start, end))
        if self.error is not None:
            raise self.error
        return [
            item
            for item in self.items
            if start <= item.date <= end and item.source_id.rpartition(":")[0] in self.keys
        ]


class FakeMacroOnly:
    """발표일을 주지 않는 어댑터."""

    name = "ecos"

    def available(self) -> bool:
        return True

    def check(self) -> None:
        return None


def _event(key: str, day: dt.date, note: str | None = None) -> Event:
    return Event(
        source_id=f"{key}:{day.isoformat()}",
        date=day,
        region=Region.US,
        category=EventCategory.DATA,
        title="어댑터가 준 제목",  # 수집기는 설정의 제목을 쓴다
        note=note,
    )


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config=config, session_factory=create_session_factory(engine))


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch, config: Config) -> dict[str, FakeReleaseSource]:
    """초기 설정의 세 어댑터를 가짜로 등록한다."""
    fakes = {name: FakeReleaseSource(name) for name in ("bls", "bea", "fred")}
    _register(monkeypatch, config, *fakes.values())
    return fakes


def _register(monkeypatch: pytest.MonkeyPatch, config: Config, *fakes: object) -> None:
    factories = [lambda _config, fake=fake: fake for fake in fakes]
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", factories)
    routing.register_adapters(config)


def _put(session: Session, key: str, value: Any) -> None:
    settings.put(session, key, value)
    session.commit()


def _rows(session: Session, source: str) -> list[models.Event]:
    session.expire_all()
    return list(
        session.scalars(
            select(models.Event)
            .where(models.Event.source == source)
            .order_by(models.Event.date, models.Event.source_id)
        )
    )


def _states(session: Session, source: str) -> dict[str, tuple[bool, bool]]:
    """`source_id` → (켜짐, 사용자가 끔)."""
    return {row.source_id: (row.is_active, row.disabled_by_user) for row in _rows(session, source)}


def _add_manual(session: Session, day: dt.date, title: str, **values: object) -> int:
    row = models.Event(
        source="manual",
        source_id=f"{title}:{day.isoformat()}",
        date=day,
        region=Region.US,
        category=EventCategory.DATA,
        importance="high",
        title=title,
        **values,
    )
    session.add(row)
    session.commit()
    return row.id


def _edit(session: Session, source: str, source_id: str, **values: object) -> None:
    """관리 화면에서 이벤트를 고친 것처럼 값을 바꾼다."""
    row = session.scalars(
        select(models.Event).where(
            models.Event.source == source, models.Event.source_id == source_id
        )
    ).one()
    for name, value in values.items():
        setattr(row, name, value)
    session.commit()


ON, OFF, OFF_BY_USER = (True, False), (False, False), (False, True)


# --- 발표일 ---


def test_collect_first_load_fills_fields_from_settings(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    gdp_day = dt.date(2027, 1, 28)
    sources["bls"].items = [
        _event("cpi", CPI_JAN, "한국시간 22:30"),
        _event("employment", dt.date(2027, 1, 8), "한국시간 22:30"),
        _event("cpi", dt.date(2027, 3, 28), "한국시간 21:30"),  # 90일 밖이라 받지 않는다
    ]
    sources["bea"].items = [
        _event("gdp", gdp_day, "한국시간 22:30"),
        _event("pce", gdp_day, "한국시간 22:30"),
    ]
    sources["fred"].items = [_event("retail", dt.date(2027, 1, 15))]

    result = events.collect(context, NOW)

    assert result == JobResult(row_count=RULE_COUNT + 5, adapters=("bls", "bea", "fred"))
    for fake in sources.values():
        assert fake.calls == [(TODAY, END)]  # 오늘(한국 날짜)부터 90일 뒤까지
    assert sources["bls"].keys == ["cpi", "employment"] and sources["fred"].keys == ["retail"]
    cpi, employment = _rows(session, "bls")[1], _rows(session, "bls")[0]
    assert (cpi.source_id, cpi.date, cpi.region, cpi.category) == (
        "cpi:2027-01-13",
        CPI_JAN,
        "US",
        "data",
    )
    assert (cpi.title, cpi.importance, cpi.related, cpi.note) == (
        "미국 소비자물가",
        "high",
        ["US_CPI", "US_BOND_10Y"],
        "한국시간 22:30",
    )
    assert (cpi.is_active, cpi.disabled_by_user, cpi.symbol_id) == (True, False, None)
    assert employment.title == "미국 고용 보고서" and employment.related == ["US_BOND_10Y", "DXY"]
    # GDP와 개인소비지출은 같은 날 두 줄이다
    assert [(row.source_id, row.title, row.importance) for row in _rows(session, "bea")] == [
        ("gdp:2027-01-28", "미국 GDP", "normal"),
        ("pce:2027-01-28", "미국 개인소비지출 물가", "normal"),
    ]
    # FRED는 메모를 주지 않아 설정의 기본 메모를 쓴다
    retail = _rows(session, "fred")[0]
    assert (retail.title, retail.note) == ("미국 소매판매", "한국시간 22:30 (서머타임 21:30)")


def test_collect_again_changes_nothing(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("cpi", CPI_FEB)]
    events.collect(context, NOW)
    count = len(session.scalars(select(models.Event)).all())

    assert events.collect(context, NOW) == JobResult(adapters=("bls", "bea", "fred"))
    session.expire_all()
    assert len(session.scalars(select(models.Event)).all()) == count == RULE_COUNT + 2


def test_collect_adds_new_dates(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN)]
    events.collect(context, NOW)

    sources["bls"].items.append(_event("cpi", CPI_FEB))
    assert events.collect(context, NOW).row_count == 1
    assert _states(session, "bls") == {"cpi:2027-01-13": ON, "cpi:2027-02-10": ON}


def test_collect_date_change_turns_old_off_and_adds_new(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("cpi", CPI_FEB), _event("cpi", CPI_MAR)]
    events.collect(context, NOW)

    # 2월 발표가 이틀 미뤄졌다
    sources["bls"].items[1] = _event("cpi", dt.date(2027, 2, 12))
    assert events.collect(context, NOW).row_count == 2
    assert _states(session, "bls") == {
        "cpi:2027-01-13": ON,
        "cpi:2027-02-10": OFF,  # 수집이 껐다. 사용자가 끈 것으로 표시하지 않는다
        "cpi:2027-02-12": ON,
        "cpi:2027-03-10": ON,
    }


def test_collect_empty_response_turns_nothing_off(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("employment", dt.date(2027, 1, 8))]
    events.collect(context, NOW)

    # 출처가 다음 해 일정을 아직 올리지 않았다(연말의 FRED). 받아 둔 일정을 끄지 않는다
    sources["bls"].items = []
    assert events.collect(context, NOW).row_count == 0
    assert set(_states(session, "bls").values()) == {ON}
    # 한 발표만 비어도 그 발표는 건드리지 않는다. 날짜를 받은 발표는 목록에 없는 것을 끈다
    sources["bls"].items = [_event("employment", dt.date(2027, 2, 5))]
    events.collect(context, NOW)
    assert _states(session, "bls") == {
        "cpi:2027-01-13": ON,
        "employment:2027-01-08": OFF,
        "employment:2027-02-05": ON,
    }


def test_collect_nearest_release_postponed_turns_old_date_off(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("cpi", CPI_FEB), _event("cpi", CPI_MAR)]
    events.collect(context, NOW)

    # 가장 가까운 1월 발표가 1주일 미뤄졌다. 옛 날짜는 받은 날짜의 가장 이른 날보다 앞이다
    sources["bls"].items[0] = _event("cpi", dt.date(2027, 1, 20))
    assert events.collect(context, NOW).row_count == 2
    assert _states(session, "bls") == {
        "cpi:2027-01-13": OFF,
        "cpi:2027-01-20": ON,
        "cpi:2027-02-10": ON,
        "cpi:2027-03-10": ON,
    }


def test_collect_farthest_release_moved_earlier_turns_old_date_off(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("cpi", CPI_FEB), _event("cpi", CPI_MAR)]
    events.collect(context, NOW)

    # 가장 먼 3월 발표가 닷새 당겨졌다. 옛 날짜는 받은 날짜의 가장 늦은 날보다 뒤다
    sources["bls"].items[2] = _event("cpi", dt.date(2027, 3, 5))
    assert events.collect(context, NOW).row_count == 2
    assert _states(session, "bls") == {
        "cpi:2027-01-13": ON,
        "cpi:2027-02-10": ON,
        "cpi:2027-03-05": ON,
        "cpi:2027-03-10": OFF,
    }


def test_collect_only_release_postponed_turns_old_date_off(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bea"].items = [_event("gdp", dt.date(2027, 1, 28))]
    events.collect(context, NOW)

    sources["bea"].items = [_event("gdp", dt.date(2027, 2, 4))]
    assert events.collect(context, NOW).row_count == 2
    assert _states(session, "bea") == {"gdp:2027-01-28": OFF, "gdp:2027-02-04": ON}


def test_collect_this_year_only_keeps_next_year_events(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    year_end = dt.date(2026, 12, 30)
    sources["bls"].items = [
        _event("cpi", dt.date(2026, 12, 29)),
        _event("cpi", CPI_JAN),
        _event("cpi", CPI_FEB),
    ]
    events.collect(context, NOW)

    # 다음 해 화면이 아직 공개되지 않아(404) 올해분만 받았다. 올해의 옛 날짜만 끄고 다음 해의
    # 이벤트는 받은 목록에 없어도 그대로 둔다
    sources["bls"].items = [_event("cpi", year_end)]
    assert events.collect(context, NOW).row_count == 2
    assert _states(session, "bls") == {
        "cpi:2026-12-29": OFF,
        "cpi:2026-12-30": ON,
        "cpi:2027-01-13": ON,
        "cpi:2027-02-10": ON,
    }
    # 다음 해 날짜를 하나라도 받으면 수집 기간 끝까지 본다
    sources["bls"].items = [_event("cpi", year_end), _event("cpi", CPI_FEB)]
    assert events.collect(context, NOW).row_count == 1
    assert _states(session, "bls")["cpi:2027-01-13"] == OFF


def test_collect_leaves_other_sources_and_past_events_alone(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("cpi", CPI_MAR)]
    sources["fred"].items = [_event("retail", CPI_FEB)]
    events.collect(context, NOW)

    # 한 달 뒤에 실행한다. 1월 발표는 지난 일이라 목록에 없어도 끄지 않는다
    later = NOW + dt.timedelta(days=31)
    events.collect(context, later)
    assert _states(session, "bls") == {"cpi:2027-01-13": ON, "cpi:2027-03-10": ON}
    assert _states(session, "fred") == {"retail:2027-02-10": ON}


def test_collect_keeps_events_the_user_turned_off(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("cpi", CPI_FEB)]
    events.collect(context, NOW)
    _edit(session, "bls", "cpi:2027-01-13", is_active=False, disabled_by_user=True)

    assert events.collect(context, NOW).row_count == 0
    assert _states(session, "bls") == {"cpi:2027-01-13": OFF_BY_USER, "cpi:2027-02-10": ON}
    # 사용자가 다시 켜면(표시를 거짓으로 돌린다) 수집도 그대로 둔다
    _edit(session, "bls", "cpi:2027-01-13", is_active=True, disabled_by_user=False)
    events.collect(context, NOW)
    assert _states(session, "bls")["cpi:2027-01-13"] == ON


def test_collect_turns_on_what_it_turned_off_when_it_comes_back(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("cpi", CPI_FEB), _event("cpi", CPI_MAR)]
    events.collect(context, NOW)
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("cpi", CPI_MAR)]
    events.collect(context, NOW)
    assert _states(session, "bls")["cpi:2027-02-10"] == OFF

    sources["bls"].items.append(_event("cpi", CPI_FEB))
    assert events.collect(context, NOW).row_count == 1
    assert _states(session, "bls")["cpi:2027-02-10"] == ON


def test_collect_does_not_revert_what_the_user_edited(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN, "한국시간 22:30")]
    events.collect(context, NOW)
    edited = {"title": "CPI", "importance": "normal", "note": "직접 쓴 메모", "related": ["DXY"]}
    _edit(session, "bls", "cpi:2027-01-13", **edited)

    sources["bls"].items = [_event("cpi", CPI_JAN, "한국시간 23:00")]
    assert events.collect(context, NOW).row_count == 0
    row = _rows(session, "bls")[0]
    assert {name: getattr(row, name) for name in edited} == edited


def test_collect_refreshes_note_when_release_time_changes(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN, "한국시간 22:30"), _event("cpi", CPI_FEB)]
    events.collect(context, NOW)
    assert [row.note for row in _rows(session, "bls")] == ["한국시간 22:30", None]

    # 같은 날짜의 발표 시각이 바뀌었고, 메모가 없던 날짜에 시각이 생겼다
    sources["bls"].items = [
        _event("cpi", CPI_JAN, "한국시간 다음 날 00:00"),
        _event("cpi", CPI_FEB, "한국시간 22:30"),
    ]
    assert events.collect(context, NOW).row_count == 2
    assert [row.note for row in _rows(session, "bls")] == [
        "한국시간 다음 날 00:00",
        "한국시간 22:30",
    ]
    assert events.collect(context, NOW).row_count == 0  # 같은 메모면 바뀐 것이 없다
    # 출처가 시각을 주지 않게 되어도 받아 둔 메모는 지우지 않는다
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("cpi", CPI_FEB)]
    assert events.collect(context, NOW).row_count == 0
    assert _rows(session, "bls")[0].note == "한국시간 다음 날 00:00"


def test_collect_keeps_note_the_user_wrote(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN, "한국시간 22:30")]
    events.collect(context, NOW)
    _edit(session, "bls", "cpi:2027-01-13", note="12월분. 한국시간 22:30")

    sources["bls"].items = [_event("cpi", CPI_JAN, "한국시간 23:00")]
    assert events.collect(context, NOW).row_count == 0
    assert _rows(session, "bls")[0].note == "12월분. 한국시간 22:30"
    # 수집이 넣은 메모 뒤에 글을 덧붙인 것도 사용자의 메모다
    _edit(session, "bls", "cpi:2027-01-13", note="한국시간 22:30 (12월분, 예상 3.6%)")
    assert events.collect(context, NOW).row_count == 0
    assert _rows(session, "bls")[0].note == "한국시간 22:30 (12월분, 예상 3.6%)"
    # 글자 전체가 발표 시각 꼴이면 수집이 넣은 것으로 보고 새 시각으로 바꾼다
    _edit(session, "bls", "cpi:2027-01-13", note="한국시간 다음 날 00:30")
    assert events.collect(context, NOW).row_count == 1
    assert _rows(session, "bls")[0].note == "한국시간 23:00"


def test_collect_refreshes_default_note_but_not_an_extended_one(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    # FRED는 시각을 주지 않아 설정의 기본 메모가 들어간다
    default = "한국시간 22:30 (서머타임 21:30)"
    sources["fred"].items = [_event("retail", CPI_JAN), _event("retail", CPI_FEB)]
    events.collect(context, NOW)
    assert [row.note for row in _rows(session, "fred")] == [default, default]
    _edit(session, "fred", "retail:2027-02-10", note=f"{default} 12월분")

    # 출처가 시각을 주기 시작했다. 기본 메모 그대로인 것만 바꾼다
    sources["fred"].items = [
        _event("retail", CPI_JAN, "한국시간 22:30"),
        _event("retail", CPI_FEB, "한국시간 22:30"),
    ]
    assert events.collect(context, NOW).row_count == 1
    assert [row.note for row in _rows(session, "fred")] == ["한국시간 22:30", f"{default} 12월분"]


def test_collect_skips_auto_event_overlapping_an_active_manual_one(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("cpi", CPI_FEB)]
    manual_id = _add_manual(session, CPI_JAN, "미국 소비자물가")
    _add_manual(session, CPI_FEB, "미국 소비자물가 (잠정)")  # 제목이 다르면 겹치지 않는다
    _add_manual(session, CPI_FEB, "미국 소비자물가", is_active=False)  # 꺼진 것도 겹치지 않는다

    events.collect(context, NOW)
    assert _states(session, "bls") == {"cpi:2027-02-10": ON}

    # 직접 등록을 끄면 다음 실행에서 자동 이벤트가 생긴다
    session.get_one(models.Event, manual_id).is_active = False
    session.commit()
    assert events.collect(context, NOW).row_count == 1
    assert _states(session, "bls") == {"cpi:2027-01-13": ON, "cpi:2027-02-10": ON}
    # 직접 등록한 이벤트는 수집이 건드리지 않는다
    assert len(_rows(session, "manual")) == 3


def test_collect_turns_off_existing_auto_event_when_manual_one_is_added(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN)]
    events.collect(context, NOW)
    manual_id = _add_manual(session, CPI_JAN, "미국 소비자물가")

    assert events.collect(context, NOW).row_count == 1
    assert _states(session, "bls") == {"cpi:2027-01-13": OFF}
    assert events.collect(context, NOW).row_count == 0  # 겹치는 동안은 꺼 둔다
    # 직접 등록을 끄면 자동 이벤트를 다시 켠다
    session.get_one(models.Event, manual_id).is_active = False
    session.commit()
    events.collect(context, NOW)
    assert _states(session, "bls") == {"cpi:2027-01-13": ON}


def test_collect_drops_events_of_unknown_releases(
    sources: dict[str, FakeReleaseSource],
    context: JobContext,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    received = [_event("cpi", CPI_JAN), _event("ppi", CPI_JAN)]
    monkeypatch.setattr(sources["bls"], "events", lambda start, end: received)
    with caplog.at_level(logging.WARNING, logger="alpha_desk.collectors.events"):
        events.collect(context, NOW)
    assert list(_states(session, "bls")) == ["cpi:2027-01-13"]
    assert "설정에 없는 발표를 받아 버립니다(ppi:2027-01-13)" in caplog.text


def test_collect_passes_current_releases_on_every_run(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("employment", dt.date(2027, 1, 8))]
    events.collect(context, NOW)
    assert len(_rows(session, "bls")) == 2

    # 관리 화면에서 발표를 하나 빼고 제목을 바꿨다. 다음 실행에 반영된다
    releases = copy.deepcopy(settings.DEFAULTS["event.releases"])
    releases = [item for item in releases if item["key"] != "employment"]
    releases[0]["title"] = "미국 CPI"
    _put(session, "event.releases", releases)
    sources["bls"].items.append(_event("cpi", CPI_FEB))
    events.collect(context, NOW)

    assert sources["bls"].keys == ["cpi"]
    assert [(row.source_id, row.title, row.is_active) for row in _rows(session, "bls")] == [
        ("employment:2027-01-08", "미국 고용 보고서", True),  # 뺀 발표의 이벤트는 그대로 둔다
        ("cpi:2027-01-13", "미국 소비자물가", True),  # 이미 있는 이벤트는 제목을 바꾸지 않는다
        ("cpi:2027-02-10", "미국 CPI", True),
    ]


# --- 규칙 ---


def test_collect_rule_events_from_december_include_march_quad_witching(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    assert events.collect(context, NOW).row_count == RULE_COUNT

    rows = _rows(session, "rule")
    assert [(row.source_id, row.title, row.importance) for row in rows] == [
        ("kr_trade:2027-01-01", "한국 수출입동향", "normal"),
        ("kr_option_expiry:2027-01-14", "한국 옵션 만기일", "normal"),
        ("us_option_expiry:2027-01-15", "미국 옵션 만기일", "normal"),
        ("kr_trade:2027-02-01", "한국 수출입동향", "normal"),
        ("kr_option_expiry:2027-02-11", "한국 옵션 만기일", "normal"),
        ("us_option_expiry:2027-02-19", "미국 옵션 만기일", "normal"),
        ("kr_trade:2027-03-01", "한국 수출입동향", "normal"),  # 휴일이어도 1일이다
        ("kr_option_expiry:2027-03-11", "한국 선물·옵션 동시만기일", "high"),
        ("us_option_expiry:2027-03-19", "미국 옵션 만기일", "normal"),
    ]
    trade, expiry, us_expiry = rows[0], rows[1], rows[2]
    assert (trade.region, trade.category, trade.related, trade.note) == (
        "KR",
        "data",
        ["USD_KRW"],
        None,
    )
    assert (expiry.region, expiry.category, expiry.related) == ("KR", "market", None)
    assert (us_expiry.region, us_expiry.date) == ("US", dt.date(2027, 1, 15))
    assert all(row.is_active and not row.disabled_by_user for row in rows)


def test_collect_rule_events_in_june_ignore_holidays(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    now = dt.datetime(2027, 3, 31, 22, 0, tzinfo=dt.UTC)  # 한국시간 4월 1일. 6월 30일까지 본다
    events.collect(context, now)

    found = {row.source_id: (row.title, row.importance) for row in _rows(session, "rule")}
    assert list(found) == [
        "kr_trade:2027-04-01",  # 오늘도 든다
        "kr_option_expiry:2027-04-08",
        "us_option_expiry:2027-04-16",
        "kr_trade:2027-05-01",
        "kr_option_expiry:2027-05-13",
        "us_option_expiry:2027-05-21",
        "kr_trade:2027-06-01",
        "kr_option_expiry:2027-06-10",
        "us_option_expiry:2027-06-18",  # 휴일(준틴스)이지만 규칙은 휴일을 보지 않는다
    ]
    assert found["kr_option_expiry:2027-06-10"] == ("한국 선물·옵션 동시만기일", "high")
    assert found["us_option_expiry:2027-06-18"] == ("미국 옵션 만기일", "normal")


def test_collect_rule_holiday_fix_by_user_is_kept(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    # 명세의 방법: 휴일과 겹친 만기일을 끄고 실제 날짜를 직접 등록한다
    now = dt.datetime(2027, 3, 31, 22, 0, tzinfo=dt.UTC)
    events.collect(context, now)
    _edit(session, "rule", "us_option_expiry:2027-06-18", is_active=False, disabled_by_user=True)
    _add_manual(session, dt.date(2027, 6, 17), "미국 옵션 만기일")

    assert events.collect(context, now).row_count == 0
    assert _states(session, "rule")["us_option_expiry:2027-06-18"] == OFF_BY_USER
    assert len(_rows(session, "manual")) == 1


def test_collect_changed_rule_moves_dates_and_removed_rule_is_left_alone(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    events.collect(context, NOW)
    rules = copy.deepcopy(settings.DEFAULTS["event.rules"])
    us_expiry = next(rule for rule in rules if rule["key"] == "us_option_expiry")
    us_expiry["nth"] = 4  # 셋째 금요일에서 넷째 금요일로
    _put(session, "event.rules", [rule for rule in rules if rule["key"] != "kr_trade"])

    assert events.collect(context, NOW).row_count == 6  # 새 날짜 셋을 넣고 옛 날짜 셋을 껐다
    states = _states(session, "rule")
    # 규칙 이벤트는 수집 기간 전체에서 끈다. 새 날짜(1월 22일~3월 26일)보다 앞선 1월 15일도 꺼진다
    assert [states[f"us_option_expiry:2027-{day}"] for day in ("01-15", "02-19", "03-19")] == [
        OFF
    ] * 3
    assert [states[f"us_option_expiry:2027-{day}"] for day in ("01-22", "02-26", "03-26")] == [
        ON
    ] * 3
    # 설정에서 지운 규칙의 이벤트는 건드리지 않는다
    assert [states[f"kr_trade:2027-0{month}-01"] for month in (1, 2, 3)] == [ON] * 3


def test_collect_changed_rule_leaves_past_dates_alone(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    events.collect(context, NOW)
    rules = copy.deepcopy(settings.DEFAULTS["event.rules"])
    next(rule for rule in rules if rule["key"] == "kr_trade")["day"] = 2
    _put(session, "event.rules", rules)

    # 1월 10일에 실행한다. 지난 1월 1일은 그대로 두고 앞날의 옛 날짜(2~4월 1일)만 끈다
    events.collect(context, NOW + dt.timedelta(days=14))
    states = _states(session, "rule")
    assert states["kr_trade:2027-01-01"] == ON
    assert [states[f"kr_trade:2027-0{month}-01"] for month in (2, 3)] == [OFF] * 2
    assert [states[f"kr_trade:2027-0{month}-02"] for month in (2, 3, 4)] == [ON] * 3


def test_collect_rule_day_missing_in_a_month_is_skipped(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    rule = {
        "key": "month_end",
        "title": "말일",
        "region": "ETC",
        "category": "other",
        "importance": "normal",
        "day": 31,
    }
    fifth = rule | {"key": "fifth_fri", "title": "다섯째 금요일", "nth": 5, "weekday": "fri"}
    del fifth["day"]
    _put(session, "event.rules", [rule, fifth])

    events.collect(context, NOW)
    assert list(_states(session, "rule")) == [
        "month_end:2026-12-31",
        "fifth_fri:2027-01-29",
        "month_end:2027-01-31",  # 2월에는 31일도 다섯째 금요일도 없다
    ]
    row = _rows(session, "rule")[0]
    assert (row.region, row.category, row.related, row.note) == ("ETC", "other", None, None)


# --- 실패와 건너뛰기 ---


def test_collect_partial_failure_continues_and_leaves_failed_adapter_alone(
    sources: dict[str, FakeReleaseSource],
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sources["bls"].items = [_event("cpi", CPI_JAN), _event("cpi", CPI_FEB)]
    events.collect(context, NOW)

    sources["bls"].error = FormatChangedError("bls", "events", "화면이 바뀜", "<html>")
    sources["bea"].error = TemporaryError("bea", "events", "HTTP 503")
    sources["fred"].items = [_event("retail", dt.date(2027, 1, 15))]
    _edit(session, "rule", "kr_trade:2027-01-01", is_active=False)  # 수집이 꺼 둔 것처럼
    with caplog.at_level(logging.WARNING, logger="alpha_desk.collectors.events"):
        result = events.collect(context, NOW)

    assert result == JobResult(
        row_count=2,  # 규칙 이벤트 하나를 다시 켜고 소매판매 하나를 넣었다
        failed_targets=("bls", "bea"),
        adapters=("bls", "bea", "fred"),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response="<html>",
        format_changes=(FormatChange("bls", "화면이 바뀜"),),  # 일시 장애는 싣지 않는다
    )
    assert _states(session, "bls") == {"cpi:2027-01-13": ON, "cpi:2027-02-10": ON}
    assert _states(session, "fred") == {"retail:2027-01-15": ON}
    assert "이벤트 bls 실패" in caplog.text and "이벤트 bea 실패" in caplog.text


def test_collect_skips_unconfigured_adapter(
    monkeypatch: pytest.MonkeyPatch,
    config: Config,
    context: JobContext,
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bls, bea = FakeReleaseSource("bls", available=False), FakeReleaseSource("bea")
    fred = FakeReleaseSource("fred", available=False)
    bls.items = [_event("cpi", CPI_JAN)]
    bea.items = [_event("gdp", dt.date(2027, 1, 28))]
    _register(monkeypatch, config, bls, bea, fred)

    with caplog.at_level(logging.INFO, logger="alpha_desk.collectors.events"):
        result = events.collect(context, NOW)

    # 실패로 치지 않는다. 규칙 이벤트와 설정된 어댑터는 진행한다
    assert result == JobResult(row_count=RULE_COUNT + 1, adapters=("bea",))
    assert bls.calls == [] and _rows(session, "bls") == []
    assert "이벤트 bls 건너뜀: 설정되지 않았습니다" in caplog.text


def test_collect_release_with_wrong_adapter_is_a_failed_target(
    monkeypatch: pytest.MonkeyPatch, config: Config, context: JobContext, session: Session
) -> None:
    # 등록되지 않은 이름(`nope`)과 발표일을 주지 않는 어댑터(`ecos`)
    _register(monkeypatch, config, FakeMacroOnly())
    releases = copy.deepcopy(settings.DEFAULTS["event.releases"][:2])
    releases[0]["adapter"], releases[1]["adapter"] = "nope", "ecos"
    _put(session, "event.releases", releases)

    assert events.collect(context, NOW) == JobResult(
        row_count=RULE_COUNT,
        failed_targets=("nope", "ecos"),
        error_kind=ErrorKind.NOT_SUPPORTED,
    )


def _release(**changes: Any) -> list[dict[str, Any]]:
    return [settings.DEFAULTS["event.releases"][0] | changes]


def _rule(**changes: Any) -> list[dict[str, Any]]:
    return [settings.DEFAULTS["event.rules"][0] | changes]


def _rule_without(*fields: str, **changes: Any) -> list[dict[str, Any]]:
    rule = _rule(**changes)[0]
    return [{name: value for name, value in rule.items() if name not in fields}]


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("event.releases", {"cpi": {}}, "객체의 목록"),
        ("event.releases", ["cpi"], "객체의 목록"),
        ("event.releases", _release(key=""), "key"),
        ("event.releases", _release(title=None), "title"),
        ("event.releases", _release(adapter=3), "adapter"),
        ("event.releases", _release(source_code=""), "source_code"),
        ("event.releases", _release(importance="핵심"), "importance"),
        ("event.releases", _release(related="US_CPI"), "related"),
        ("event.releases", _release(note=5), "note"),
        ("event.releases", _release() * 2, "같은 key"),
        ("event.rules", "kr_option_expiry", "객체의 목록"),
        ("event.rules", _rule(region="EU"), "region"),
        ("event.rules", _rule(category="expiry"), "category"),
        ("event.rules", _rule(importance="HIGH"), "importance"),
        ("event.rules", _rule(day=1), "하나만"),  # `day`와 `nth`를 함께 적었다
        ("event.rules", _rule_without("nth", "weekday"), "하나만"),  # 둘 다 없다
        ("event.rules", _rule_without("nth"), "nth"),
        ("event.rules", _rule(nth=0), "nth"),
        ("event.rules", _rule(nth=True), "nth"),
        ("event.rules", _rule(weekday="목"), "weekday"),
        ("event.rules", _rule_without("nth", "weekday", day=32), "day"),
        ("event.rules", _rule_without("nth", "weekday", day="1"), "day"),
        ("event.rules", _rule(quarter_end="동시만기일"), "quarter_end"),
        ("event.rules", _rule(quarter_end={"name": "x"}), "quarter_end"),
        ("event.rules", _rule(quarter_end={"importance": "top"}), "importance"),
        ("event.rules", _rule() * 2, "같은 key"),
    ],
)
def test_collect_wrong_setting_shape_fails_clearly(
    key: str,
    value: Any,
    message: str,
    sources: dict[str, FakeReleaseSource],
    context: JobContext,
    session: Session,
) -> None:
    _put(session, key, value)
    with pytest.raises(ValueError, match=f"설정 {key}.*{message}"):
        events.collect(context, NOW)
    # 아무것도 받지도 저장하지도 않는다
    assert all(fake.calls == [] for fake in sources.values())
    assert session.scalars(select(models.Event)).all() == []


def test_collect_setting_without_optional_items_is_accepted(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    release = {"key": "cpi", "title": "CPI", "adapter": "bls", "source_code": "x"}
    _put(session, "event.releases", [release | {"importance": "high"}])
    _put(session, "event.rules", [])
    sources["bls"].items = [_event("cpi", CPI_JAN)]

    assert events.collect(context, NOW) == JobResult(row_count=1, adapters=("bls",))
    row = _rows(session, "bls")[0]
    assert (row.title, row.related, row.note) == ("CPI", None, None)


# --- 작업 ---


def test_events_job_records_collect_run(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    today = dt.datetime.now(events.KST).date()
    sources["bls"].items = [_event("cpi", today + dt.timedelta(days=10))]
    sources["bea"].error = TemporaryError("bea", "events", "HTTP 503")

    Scheduler(context).run_job("events")

    session.expire_all()
    run = session.scalars(select(models.CollectRun)).one()
    assert (run.job, run.status, run.adapter, run.error_kind) == (
        "events",
        RunStatus.FAILED,
        "bls, bea, fred",
        ErrorKind.TEMPORARY,
    )
    assert run.error_message == "실패한 대상: bea"
    assert _states(session, "bls") == {f"cpi:{today + dt.timedelta(days=10)}": ON}
    assert run.row_count == len(_rows(session, "rule")) + 1


def test_events_job_with_wrong_setting_records_the_reason(
    sources: dict[str, FakeReleaseSource], context: JobContext, session: Session
) -> None:
    _put(session, "event.rules", {"kr_trade": 1})
    Scheduler(context).run_job("events")

    session.expire_all()
    run = session.scalars(select(models.CollectRun)).one()
    assert (run.status, run.error_kind) == (RunStatus.FAILED, ErrorKind.UNEXPECTED)
    assert "설정 event.rules는 객체의 목록이어야 합니다" in (run.error_message or "")
