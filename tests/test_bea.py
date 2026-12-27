import datetime as dt
import json
from collections.abc import Callable
from operator import attrgetter
from pathlib import Path
from typing import Any

import httpx
import pytest

from alpha_desk import settings
from alpha_desk.adapters.bea import BeaAdapter
from alpha_desk.adapters.http import RETRY_DELAYS
from alpha_desk.config import Config
from alpha_desk.domain import Event, EventCategory, FormatChangedError, Region, TemporaryError
from tests import adapter_contract as contract

FIXTURE = Path(__file__).parent / "fixtures" / "bea" / "release_dates.json"
RELEASES: list[dict[str, Any]] = settings.DEFAULTS["event.releases"]
EMAIL = "contact-for-test@example.com"
Y2027 = (dt.date(2027, 1, 1), dt.date(2027, 12, 31))
by_event = attrgetter("date", "source_id")  # GDP와 개인소비지출은 발표일이 같다

DATES_2027 = [
    "01-28", "02-25", "03-31", "04-29", "05-27", "06-25",
    "07-29", "08-25", "09-30", "10-28", "11-24", "12-22",
]  # fmt: skip

Respond = Callable[[httpx.Request], httpx.Response | None]


class FakeBea:
    """가짜 BEA. `respond`가 응답을 주지 않으면 표본을 준다."""

    def __init__(self, respond: Respond | None = None) -> None:
        self.respond = respond
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET"
        assert str(request.url) == "https://apps.bea.gov/API/signup/release_dates.json"
        response = self.respond(request) if self.respond else None
        return response or httpx.Response(200, content=FIXTURE.read_bytes())

    def adapter(self, releases: list[dict[str, Any]] | None = None) -> BeaAdapter:
        # 연락처가 설정되어 있어도 BEA 요청에는 싣지 않는다
        config = Config(_env_file=None, db_path="unused.db", user_email=EMAIL)
        return BeaAdapter(
            config,
            transport=httpx.MockTransport(self),
            sleep=self.sleeps.append,
            releases=RELEASES if releases is None else releases,
        )


def _edited(edit: Callable[[dict[str, Any]], None]) -> Respond:
    """표본을 고쳐서 주는 응답 함수."""

    def respond(_request: httpx.Request) -> httpx.Response:
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        edit(payload)
        return httpx.Response(200, json=payload)

    return respond


def _dates(events: list[Event], key: str) -> list[str]:
    return [f"{event.date:%m-%d}" for event in events if event.source_id.startswith(f"{key}:")]


# --- 계약 테스트(어댑터 명세 7절). 키가 없어 인증 실패가 없고, 파일 하나라 나눠 오지 않는다 ---


def test_contract_normal() -> None:
    server = FakeBea()
    events = contract.check_normal(lambda: server.adapter().events(*Y2027), Event, 24, by_event)
    assert len(server.requests) == 1
    assert events[:2] == [
        Event(
            source_id="gdp:2027-01-28",
            date=dt.date(2027, 1, 28),
            region=Region.US,
            category=EventCategory.DATA,
            title="미국 GDP",
            note="한국시간 22:30",
        ),
        Event(
            source_id="pce:2027-01-28",
            date=dt.date(2027, 1, 28),
            region=Region.US,
            category=EventCategory.DATA,
            title="미국 개인소비지출 물가",
            note="한국시간 22:30",
        ),
    ]


def test_contract_missing_field() -> None:
    server = FakeBea(_edited(lambda payload: payload.pop("Personal Income and Outlays")))
    error = contract.check_missing_field(lambda: server.adapter().events(*Y2027))
    assert "'Personal Income and Outlays'" in error.cause and error.raw_response


@pytest.mark.parametrize("status", [429, 503])
def test_contract_temporary(status: int) -> None:
    server = FakeBea(lambda _request: httpx.Response(status, text="busy"))
    error = contract.check_temporary(
        lambda: server.adapter().events(*Y2027), lambda: len(server.requests)
    )
    assert error.adapter == "bea" and error.operation == "events"
    assert [delay for delay in server.sleeps if delay in RETRY_DELAYS] == [*RETRY_DELAYS]


def test_contract_empty() -> None:
    server = FakeBea()
    contract.check_empty(lambda: server.adapter().events(dt.date(2027, 1, 1), dt.date(2027, 1, 27)))


# --- 설정과 요청 ---


def test_available_without_any_key() -> None:
    config = Config(_env_file=None, db_path="unused.db")
    assert BeaAdapter(config, transport=httpx.MockTransport(FakeBea())).available() is True


def test_request_carries_no_contact() -> None:
    server = FakeBea()
    server.adapter().events(*Y2027)
    agent = server.requests[0].headers["User-Agent"]
    assert agent == "data-collector/0.1" and "@" not in agent


def test_no_configured_release_makes_no_request() -> None:
    server = FakeBea()
    others = [item for item in RELEASES if item["adapter"] != "bea"]
    assert server.adapter(releases=others).events(*Y2027) == []
    assert server.requests == []


def test_set_releases_picks_own_share() -> None:
    server = FakeBea()
    adapter = server.adapter(releases=[])
    adapter.set_releases(RELEASES)
    events = adapter.events(*Y2027)
    assert {event.source_id.split(":")[0] for event in events} == {"gdp", "pce"}


# --- 날짜와 메모 ---


def test_dates_of_2027() -> None:
    events = FakeBea().adapter().events(*Y2027)
    assert _dates(events, "gdp") == DATES_2027
    assert _dates(events, "pce") == DATES_2027


def test_note_follows_daylight_saving() -> None:
    # 발표는 동부시간 08:30이다. 파일의 UTC 시각이 서머타임에 한 시간 당겨진다
    notes = {
        f"{event.date:%m-%d}": event.note
        for event in FakeBea().adapter().events(*Y2027)
        if event.source_id.startswith("gdp:")
    }
    assert notes["02-25"] == "한국시간 22:30" and notes["03-31"] == "한국시간 21:30"
    assert notes["10-28"] == "한국시간 21:30" and notes["11-24"] == "한국시간 22:30"


def test_date_is_eastern_day_not_utc_day() -> None:
    # UTC로는 다음 날 02:00이지만 미국 동부는 전날 21:00이다
    def edit(payload: dict[str, Any]) -> None:
        payload["Gross Domestic Product"]["release_dates"] = ["2027-01-29T02:00:00+00:00"]

    events = FakeBea(_edited(edit)).adapter(releases=RELEASES[2:3]).events(*Y2027)
    assert [(event.source_id, event.note) for event in events] == [
        ("gdp:2027-01-28", "한국시간 다음 날 11:00")
    ]


@pytest.mark.parametrize(
    ("stamp", "day", "note"),
    [
        # 동부 10:00 발표. 겨울에는 한국 날짜가 넘어가고 여름에는 같은 날이다
        ("2027-01-28T15:00:00+00:00", "2027-01-28", "한국시간 다음 날 00:00"),
        ("2027-07-29T14:00:00+00:00", "2027-07-29", "한국시간 23:00"),
        # 동부 08:30 발표는 철에 상관없이 같은 날이다
        ("2027-01-28T13:30:00+00:00", "2027-01-28", "한국시간 22:30"),
        ("2027-07-29T12:30:00+00:00", "2027-07-29", "한국시간 21:30"),
    ],
)
def test_note_marks_next_korean_day(stamp: str, day: str, note: str) -> None:
    def edit(payload: dict[str, Any]) -> None:
        payload["Gross Domestic Product"]["release_dates"] = [stamp]

    events = FakeBea(_edited(edit)).adapter(releases=RELEASES[2:3]).events(*Y2027)
    assert [(event.source_id, event.note) for event in events] == [(f"gdp:{day}", note)]


def test_repeated_time_makes_one_event() -> None:
    def edit(payload: dict[str, Any]) -> None:
        payload["Gross Domestic Product"]["release_dates"] = ["2027-01-28T13:30:00+00:00"] * 2

    events = FakeBea(_edited(edit)).adapter(releases=RELEASES[2:3]).events(*Y2027)
    assert [event.source_id for event in events] == ["gdp:2027-01-28"]


def test_range_is_inclusive() -> None:
    events = FakeBea().adapter().events(dt.date(2027, 1, 28), dt.date(2027, 2, 25))
    assert [event.source_id for event in events] == [
        "gdp:2027-01-28",
        "pce:2027-01-28",
        "gdp:2027-02-25",
        "pce:2027-02-25",
    ]


# --- 형식 변경 ---


@pytest.mark.parametrize(
    ("value", "cause"),
    [
        ({"dates": []}, "발표일이 없습니다"),
        ("2027-01-28", "발표일이 없습니다"),
        ({"release_dates": ["01/28/2027"]}, "시각을 읽을 수 없습니다"),
        ({"release_dates": [20270128]}, "시각을 읽을 수 없습니다"),
        ({"release_dates": ["2027-01-28T13:30:00"]}, "시간대가 없습니다"),
    ],
)
def test_malformed_release_is_format_changed(value: Any, cause: str) -> None:
    def edit(payload: dict[str, Any]) -> None:
        payload["Gross Domestic Product"] = value

    with pytest.raises(FormatChangedError, match=cause):
        FakeBea(_edited(edit)).adapter().events(*Y2027)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>maintenance</html>"),
        httpx.Response(200, json=["Gross Domestic Product"]),
        httpx.Response(404, text="not found"),
        httpx.Response(403, text="forbidden"),
    ],
)
def test_unexpected_response_is_format_changed(response: httpx.Response) -> None:
    server = FakeBea(lambda _request: response)
    with pytest.raises(FormatChangedError):
        server.adapter().events(*Y2027)
    assert len(server.requests) == 1


# --- 점검 ---


def test_check_reads_file_once() -> None:
    server = FakeBea()
    server.adapter().check()
    assert len(server.requests) == 1


def test_check_missing_release_is_format_changed() -> None:
    server = FakeBea(_edited(lambda payload: payload.pop("Gross Domestic Product")))
    with pytest.raises(FormatChangedError):
        server.adapter().check()


def test_check_server_error_is_temporary() -> None:
    server = FakeBea(lambda _request: httpx.Response(500))
    with pytest.raises(TemporaryError):
        server.adapter().check()
