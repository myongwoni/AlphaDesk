import datetime as dt
import logging
from collections.abc import Callable, Mapping
from operator import attrgetter
from pathlib import Path
from typing import Any

import httpx
import pytest

from alpha_desk import settings
from alpha_desk.adapters import bls
from alpha_desk.adapters.bls import BlsAdapter
from alpha_desk.adapters.http import MASK, RETRY_DELAYS
from alpha_desk.config import Config
from alpha_desk.domain import (
    AuthError,
    Event,
    EventCategory,
    FormatChangedError,
    Region,
    TemporaryError,
)
from tests import adapter_contract as contract

FIXTURES = Path(__file__).parent / "fixtures" / "bls"
EMAIL = "Contact-For-Test@example.com"
RELEASES: list[dict[str, Any]] = settings.DEFAULTS["event.releases"]
CALENDAR_PATH = "/schedule/news_release/bls.ics"
Y2026 = (dt.date(2026, 1, 1), dt.date(2026, 12, 31))
Y2027 = (dt.date(2027, 1, 1), dt.date(2027, 12, 31))
by_event = attrgetter("date", "source_id")  # 같은 날 두 발표가 겹칠 수 있다

CPI_2027 = [
    "01-13", "02-11", "03-10", "04-13", "05-12", "06-10",
    "07-14", "08-11", "09-14", "10-14", "11-10", "12-10",
]  # fmt: skip
EMPLOYMENT_2027 = [
    "01-08", "02-05", "03-05", "04-02", "05-07", "06-04",
    "07-02", "08-06", "09-03", "10-08", "11-05", "12-03",
]  # fmt: skip

Respond = Callable[[httpx.Request], httpx.Response | None]


def _screen_path(year: int) -> str:
    return f"/schedule/{year}/home.htm"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeBls:
    """가짜 BLS. `respond`가 응답을 주지 않으면 표본을, 표본도 없으면 404를 준다."""

    def __init__(self, respond: Respond | None = None) -> None:
        self.respond = respond
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET" and request.url.host == "www.bls.gov"
        response = self.respond(request) if self.respond else None
        if response is not None:
            return response
        path = request.url.path
        name = "bls.ics" if path == CALENDAR_PATH else f"schedule_{path.split('/')[2]}.htm"
        if (FIXTURES / name).exists():
            return httpx.Response(200, content=(FIXTURES / name).read_bytes())
        return httpx.Response(404, text="<html><body>Page Not Found</body></html>")

    def adapter(
        self, email: str | None = EMAIL, releases: list[dict[str, Any]] | None = None
    ) -> BlsAdapter:
        config = Config(_env_file=None, db_path="unused.db", user_email=email)
        return BlsAdapter(
            config,
            transport=httpx.MockTransport(self),
            sleep=self.sleeps.append,
            releases=RELEASES if releases is None else releases,
        )

    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


def _on(responses: Mapping[str, httpx.Response | str]) -> Respond:
    """경로별로 정해 둔 응답(문자열이면 200 본문)을 준다. 없는 경로는 표본으로 넘긴다."""

    def respond(request: httpx.Request) -> httpx.Response | None:
        found = responses.get(request.url.path)
        return httpx.Response(200, text=found) if isinstance(found, str) else found

    return respond


def _dates(events: list[Event], key: str) -> list[str]:
    return [f"{event.date:%m-%d}" for event in events if event.source_id.startswith(f"{key}:")]


def _notes(events: list[Event], key: str) -> dict[str, str | None]:
    return {
        f"{event.date:%m-%d}": event.note
        for event in events
        if event.source_id.startswith(f"{key}:")
    }


# --- 계약 테스트(어댑터 명세 7절) ---


def test_contract_normal() -> None:
    server = FakeBls()
    events = contract.check_normal(lambda: server.adapter().events(*Y2027), Event, 24, by_event)
    assert server.paths() == [_screen_path(2027), CALENDAR_PATH]
    assert events[0] == Event(
        source_id="employment:2027-01-08",
        date=dt.date(2027, 1, 8),
        region=Region.US,
        category=EventCategory.DATA,
        title="미국 고용 보고서",
        note="한국시간 22:30",
    )


def test_contract_missing_field() -> None:
    page = _fixture("schedule_2027.htm").replace('class="release-list"', 'class="releases"')
    server = FakeBls(_on({_screen_path(2027): page}))
    error = contract.check_missing_field(lambda: server.adapter().events(*Y2027))
    assert "일정 표가 없습니다" in error.cause and error.raw_response


def test_contract_temporary() -> None:
    server = FakeBls(lambda _request: httpx.Response(503, text="unavailable"))
    # 화면이 장애면 남은 화면을 건너뛰고 달력 파일로 가므로, 달력 파일까지 실패해야 오류다
    attempts = lambda: server.paths().count(CALENDAR_PATH)  # noqa: E731
    error = contract.check_temporary(
        lambda: server.adapter().events(dt.date(2026, 12, 1), dt.date(2027, 3, 1)), attempts
    )
    assert server.paths() == [_screen_path(2026)] * 4 + [CALENDAR_PATH] * 4
    assert error.adapter == "bls" and error.operation == "events"
    assert [delay for delay in server.sleeps if delay in RETRY_DELAYS] == [*RETRY_DELAYS] * 2


def test_contract_auth_is_missing_email() -> None:
    server = FakeBls()
    error = contract.check_auth(lambda: server.adapter(email=None).events(*Y2027))
    assert "USER_EMAIL" in error.cause and server.requests == []


def test_contract_empty() -> None:
    # 2027년 1월의 첫 발표는 8일이다
    server = FakeBls()
    contract.check_empty(lambda: server.adapter().events(dt.date(2027, 1, 1), dt.date(2027, 1, 7)))


def test_contract_paged_reads_one_screen_per_year() -> None:
    server = FakeBls()
    call = lambda: server.adapter().events(Y2026[0], Y2027[1])  # noqa: E731
    pages = lambda: sum(path != CALENDAR_PATH for path in server.paths())  # noqa: E731
    events = contract.check_paged(call, Event, 48, pages, by_event)
    assert server.paths() == [_screen_path(2026), _screen_path(2027), CALENDAR_PATH]
    assert {event.date.year for event in events} == {2026, 2027}


# --- 설정과 요청 ---


def test_available_follows_email() -> None:
    assert FakeBls().adapter().available() is True
    assert FakeBls().adapter(email=None).available() is False


def test_requests_carry_contact_and_wait_three_seconds() -> None:
    server = FakeBls()
    server.adapter().events(Y2026[0], Y2027[1])
    agents = {request.headers["User-Agent"] for request in server.requests}
    assert agents == {f"data-collector/0.1 (contact: {EMAIL})"}
    # 첫 요청은 기다리지 않고, 뒤의 두 요청 앞에서 3초씩 쉰다
    assert len(server.sleeps) == 2
    assert all(2.9 < delay <= bls.MIN_INTERVAL for delay in server.sleeps)


def test_email_that_cannot_be_a_header_raises_auth() -> None:
    server = FakeBls()
    with pytest.raises(AuthError) as info:
        server.adapter(email="홍길동@example.com").events(*Y2027)
    assert "홍길동" not in str(info.value) and server.requests == []


def test_no_configured_release_makes_no_request() -> None:
    server = FakeBls()
    others = [item for item in RELEASES if item["adapter"] != "bls"]
    assert server.adapter(releases=others).events(*Y2027) == []
    assert server.requests == []


def test_set_releases_picks_own_share() -> None:
    server = FakeBls()
    adapter = server.adapter(releases=[])
    adapter.set_releases(RELEASES)
    events = adapter.events(*Y2027)
    assert {event.source_id.split(":")[0] for event in events} == {"cpi", "employment"}


def test_release_without_required_item_is_rejected() -> None:
    with pytest.raises(ValueError, match="event.releases"):
        FakeBls().adapter(releases=[{"key": "cpi", "adapter": "bls", "title": "미국 소비자물가"}])


# --- 화면 ---


def test_screen_dates_of_2027() -> None:
    events = FakeBls().adapter().events(*Y2027)
    assert _dates(events, "cpi") == CPI_2027
    assert _dates(events, "employment") == EMPLOYMENT_2027
    assert {event.title for event in events} == {"미국 소비자물가", "미국 고용 보고서"}
    assert all(
        event.region is Region.US and event.category is EventCategory.DATA for event in events
    )
    assert all(event.symbol is None for event in events)


def test_note_follows_daylight_saving() -> None:
    # 2027년 서머타임은 3월 14일부터 11월 7일까지다. 08:30 동부시간은 22:30 또는 21:30이다
    events = FakeBls().adapter().events(*Y2027)
    cpi = _notes(events, "cpi")
    assert cpi["03-10"] == "한국시간 22:30" and cpi["04-13"] == "한국시간 21:30"
    assert cpi["10-14"] == "한국시간 21:30" and cpi["11-10"] == "한국시간 22:30"
    employment = _notes(events, "employment")
    assert employment["03-05"] == "한국시간 22:30" and employment["11-05"] == "한국시간 21:30"


def test_similar_name_and_holiday_rows_are_left_out() -> None:
    # 2027-04-06에 `Employment Situation of Veterans`가, 2027-01-01에 시각 없는 휴일 행이 있다
    page = _fixture("schedule_2027.htm")
    assert "<strong>Employment Situation of Veterans</strong>" in page
    events = FakeBls().adapter().events(*Y2027)
    days = {event.date for event in events}
    assert dt.date(2027, 4, 6) not in days and dt.date(2027, 1, 1) not in days


def test_name_split_over_lines_still_matches() -> None:
    page = _fixture("schedule_2027.htm").replace(
        "<strong>Consumer Price Index</strong>", "<strong>Consumer  Price\n Index</strong>"
    )
    server = FakeBls(_on({_screen_path(2027): page}))
    assert _dates(server.adapter().events(*Y2027), "cpi") == CPI_2027


def test_range_is_inclusive() -> None:
    events = FakeBls().adapter().events(dt.date(2027, 1, 8), dt.date(2027, 1, 13))
    assert [event.source_id for event in events] == ["employment:2027-01-08", "cpi:2027-01-13"]


CPI_JANUARY_ROW = (
    '<tr class="release-list-odd-row">\n'
    '<td class="date-cell"><p>Wednesday, January 13, 2027</p></td>\n'
    '<td class="time-cell"><p>08:30 AM</p></td>\n'
    '<td class="desc-cell"><p><strong>Consumer Price Index</strong> for December 2026</p>'
    "</td></tr>\n"
)


def test_screen_with_cancelled_release_is_accepted() -> None:
    # 발표가 취소된 해가 있다(2025년은 11건씩이었다)
    page = _fixture("schedule_2027.htm")
    assert page.count(CPI_JANUARY_ROW) == 1
    server = FakeBls(_on({_screen_path(2027): page.replace(CPI_JANUARY_ROW, "")}))
    events = server.adapter().events(*Y2027)
    assert _dates(events, "cpi") == CPI_2027[1:]
    assert _dates(events, "employment") == EMPLOYMENT_2027


@pytest.mark.parametrize("count", [0, 13])
def test_screen_with_no_or_too_many_releases_is_format_changed(count: int) -> None:
    page = _fixture("schedule_2027.htm")
    if count:
        extra = CPI_JANUARY_ROW.replace("13,", "20,")
        page = page.replace(CPI_JANUARY_ROW, CPI_JANUARY_ROW + extra)
    else:
        page = page.replace("<strong>Consumer Price Index</strong>", "<strong>CPI</strong>")
    server = FakeBls(_on({_screen_path(2027): page}))
    with pytest.raises(FormatChangedError) as info:
        server.adapter().events(*Y2027)
    assert "'Consumer Price Index'" in info.value.cause and f"({count}건)" in info.value.cause
    assert server.paths() == [_screen_path(2027)]


def test_release_with_empty_time_is_left_out() -> None:
    page = _fixture("schedule_2027.htm").replace(
        '<td class="time-cell"><p>08:30 AM</p></td>\n'
        '<td class="desc-cell"><p><strong>Consumer Price Index</strong> for December 2026',
        '<td class="time-cell"><p>&nbsp;</p></td>\n'
        '<td class="desc-cell"><p><strong>Consumer Price Index</strong> for December 2026',
    )
    server = FakeBls(_on({_screen_path(2027): page}))
    assert _dates(server.adapter().events(*Y2027), "cpi") == CPI_2027[1:]


def test_unreadable_screen_date_is_format_changed() -> None:
    page = _fixture("schedule_2027.htm").replace("Wednesday, January 13, 2027", "2027-01-13")
    server = FakeBls(_on({_screen_path(2027): page}))
    with pytest.raises(FormatChangedError, match="날짜·시각 형식"):
        server.adapter().events(*Y2027)


# --- 화면과 달력 파일 ---


def _moved_calendar() -> str:
    """2026년 12월 소비자물가(화면 12-10)를 12-11로 옮긴 달력 파일."""
    text = _fixture("bls.ics")
    stamp = "DTSTART;TZID=US-Eastern:20261210T083000\nDURATION:PT0M\nSUMMARY:Consumer Price Index\n"
    assert text.count(stamp) == 1
    return text.replace(stamp, stamp.replace("20261210", "20261211"))


def test_screen_wins_when_calendar_differs() -> None:
    server = FakeBls(_on({CALENDAR_PATH: _moved_calendar()}))
    events = server.adapter().events(dt.date(2026, 12, 1), dt.date(2026, 12, 31))
    assert [event.source_id for event in events] == ["employment:2026-12-04", "cpi:2026-12-10"]


def test_calendar_is_used_for_year_without_screen(caplog: pytest.LogCaptureFixture) -> None:
    server = FakeBls(_on({_screen_path(2026): httpx.Response(404, text="Page Not Found")}))
    with caplog.at_level(logging.WARNING):
        events = server.adapter().events(dt.date(2026, 12, 1), dt.date(2027, 1, 31))
    # 2026년은 달력 파일, 2027년은 화면에서 온다(달력 파일에는 2027년이 없다)
    assert [event.source_id for event in events] == [
        "employment:2026-12-04",
        "cpi:2026-12-10",
        "employment:2027-01-08",
        "cpi:2027-01-13",
    ]
    assert events[0].note == "한국시간 22:30"
    assert server.paths() == [_screen_path(2026), _screen_path(2027), CALENDAR_PATH]
    assert "2026년 일정 화면을 받지 못했습니다" in caplog.text and "HTTP 404" in caplog.text


def test_calendar_date_is_used_as_is_without_screen() -> None:
    respond = _on({_screen_path(2026): httpx.Response(404), CALENDAR_PATH: _moved_calendar()})
    events = FakeBls(respond).adapter().events(dt.date(2026, 12, 1), dt.date(2026, 12, 31))
    assert [event.source_id for event in events] == ["employment:2026-12-04", "cpi:2026-12-11"]


def test_year_with_neither_screen_nor_calendar_is_empty(caplog: pytest.LogCaptureFixture) -> None:
    # 2028년 화면은 없고(404) 달력 파일은 2026년까지만 있다
    server = FakeBls()
    with caplog.at_level(logging.INFO):
        assert server.adapter().events(dt.date(2028, 1, 1), dt.date(2028, 12, 31)) == []
    assert server.paths() == [_screen_path(2028), CALENDAR_PATH]
    # 아직 공개되지 않은 해는 매일 생기는 일이라 경고로 남기지 않는다
    assert "2028년 일정이 아직 공개되지 않았습니다" in caplog.text
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_unpublished_next_year_keeps_this_year() -> None:
    respond = _on({_screen_path(2027): httpx.Response(404, text="Page Not Found")})
    server = FakeBls(respond)
    events = server.adapter().events(dt.date(2026, 12, 1), dt.date(2027, 1, 31))
    assert [event.source_id for event in events] == ["employment:2026-12-04", "cpi:2026-12-10"]
    assert server.paths() == [_screen_path(2026), _screen_path(2027), CALENDAR_PATH]


def test_calendar_failure_keeps_screen(caplog: pytest.LogCaptureFixture) -> None:
    server = FakeBls(_on({CALENDAR_PATH: httpx.Response(404, text="Page Not Found")}))
    with caplog.at_level(logging.WARNING):
        events = server.adapter().events(*Y2027)
    assert len(events) == 24
    assert "달력 파일을 받지 못했습니다" in caplog.text and "화면만 씁니다" in caplog.text


def test_calendar_crlf_lines_are_read() -> None:
    respond = _on(
        {
            _screen_path(2026): httpx.Response(404),
            CALENDAR_PATH: _fixture("bls.ics").replace("\n", "\r\n"),
        }
    )
    events = FakeBls(respond).adapter().events(*Y2026)
    assert len(_dates(events, "cpi")) == 12 and len(_dates(events, "employment")) == 12


def test_calendar_without_start_time_is_format_changed() -> None:
    text = _fixture("bls.ics").replace("DTSTART;TZID=US-Eastern:", "DTSTART;VALUE=DATE:")
    respond = _on({_screen_path(2026): httpx.Response(404), CALENDAR_PATH: text})
    with pytest.raises(FormatChangedError, match="시작 시각이 없습니다"):
        FakeBls(respond).adapter().events(*Y2026)


# --- 차단과 실패 ---


@pytest.mark.parametrize("status", [403, 429])
def test_blocked_screen_is_not_retried_and_falls_back(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    def respond(request: httpx.Request) -> httpx.Response | None:
        blocked = request.url.path != CALENDAR_PATH
        return httpx.Response(status, text="automated access denied") if blocked else None

    server = FakeBls(respond)
    with caplog.at_level(logging.WARNING):
        events = server.adapter().events(dt.date(2026, 12, 1), dt.date(2026, 12, 31))
    # 화면은 한 번만 부른다. 달력 파일에 그 해가 있으므로 달력 파일로 진행한다
    assert server.paths() == [_screen_path(2026), CALENDAR_PATH]
    assert [event.source_id for event in events] == ["employment:2026-12-04", "cpi:2026-12-10"]
    assert not [delay for delay in server.sleeps if delay in RETRY_DELAYS]
    assert f"HTTP {status}" in caplog.text and "남은 화면은 요청하지 않고" in caplog.text


@pytest.mark.parametrize(("status", "error"), [(403, AuthError), (429, TemporaryError)])
def test_blocked_screen_without_calendar_year_raises(
    status: int, error: type[AuthError | TemporaryError]
) -> None:
    def respond(request: httpx.Request) -> httpx.Response | None:
        blocked = request.url.path != CALENDAR_PATH
        return httpx.Response(status, text="automated access denied") if blocked else None

    # 2026년 화면이 차단돼 2027년 화면은 요청하지 않았고, 달력 파일에는 2027년이 없다
    server = FakeBls(respond)
    with pytest.raises(error) as info:
        server.adapter().events(dt.date(2026, 12, 1), dt.date(2027, 1, 31))
    assert server.paths() == [_screen_path(2026), CALENDAR_PATH]
    assert "2027년 일정을 받지 못했습니다" in info.value.cause
    assert "2026년" not in info.value.cause and f"HTTP {status}" in info.value.cause
    assert info.value.raw_response == "automated access denied"


def test_broken_screen_without_calendar_year_raises() -> None:
    # 404가 아닌 뜻밖의 응답은 공개 전으로 보지 않는다
    server = FakeBls(_on({_screen_path(2027): httpx.Response(400, text="Bad Request")}))
    with pytest.raises(FormatChangedError, match="2027년 일정을 받지 못했습니다"):
        server.adapter().events(*Y2027)


def test_everything_forbidden_raises_auth() -> None:
    server = FakeBls(lambda _request: httpx.Response(403, text="automated access denied"))
    with pytest.raises(AuthError) as info:
        server.adapter().events(Y2026[0], Y2027[1])
    assert "HTTP 403" in info.value.cause and info.value.raw_response == "automated access denied"
    assert server.paths() == [_screen_path(2026), CALENDAR_PATH]


def test_everything_rate_limited_raises_temporary_without_retry() -> None:
    server = FakeBls(lambda _request: httpx.Response(429, text="slow down"))
    with pytest.raises(TemporaryError) as info:
        server.adapter().events(*Y2027)
    assert "HTTP 429" in info.value.cause
    assert server.paths() == [_screen_path(2027), CALENDAR_PATH]
    assert not [delay for delay in server.sleeps if delay in RETRY_DELAYS]


def test_network_failure_is_retried_then_falls_back() -> None:
    def respond(request: httpx.Request) -> httpx.Response | None:
        if request.url.path != CALENDAR_PATH:
            raise httpx.ConnectError("연결 실패", request=request)
        return None

    server = FakeBls(respond)
    events = server.adapter().events(*Y2026)
    assert server.paths() == [_screen_path(2026)] * 4 + [CALENDAR_PATH]
    assert len(events) == 24


# --- 점검 ---


def test_check_reads_calendar_once() -> None:
    server = FakeBls()
    server.adapter().check()
    assert server.paths() == [CALENDAR_PATH]


def test_check_without_email_raises_auth() -> None:
    server = FakeBls()
    with pytest.raises(AuthError):
        server.adapter(email=None).check()
    assert server.requests == []


def test_check_forbidden_raises_auth() -> None:
    server = FakeBls(lambda _request: httpx.Response(403, text="denied"))
    with pytest.raises(AuthError):
        server.adapter().check()
    assert len(server.requests) == 1


def test_check_calendar_without_entries_is_format_changed() -> None:
    server = FakeBls(_on({CALENDAR_PATH: "<html><body>maintenance</body></html>"}))
    with pytest.raises(FormatChangedError, match="달력 파일에 일정이 없습니다"):
        server.adapter().check()


# --- 연락처를 남기지 않는다 ---


def test_email_is_masked_in_errors_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path != CALENDAR_PATH:
            raise httpx.ConnectError(f"{EMAIL} 연결 실패", request=request)
        # 소문자로 바뀌어 되돌아오는 경우도 가린다
        return httpx.Response(403, text=f"Blocked user agent: {EMAIL.lower()} / {EMAIL}")

    server = FakeBls(respond)
    with caplog.at_level(logging.DEBUG), pytest.raises(AuthError) as info:
        server.adapter().events(*Y2027)
    error = info.value
    for text in (str(error), error.cause, error.raw_response or "", caplog.text):
        assert EMAIL not in text and EMAIL.lower() not in text
    assert MASK in (error.raw_response or "")
    assert "연결 실패" in caplog.text and MASK in caplog.text


def test_email_is_not_logged_on_success_or_fallback(caplog: pytest.LogCaptureFixture) -> None:
    respond = _on({_screen_path(2026): httpx.Response(403, text=f"denied {EMAIL}")})
    server = FakeBls(respond)
    with caplog.at_level(logging.DEBUG):
        server.adapter().events(*Y2026)
        FakeBls().adapter().events(*Y2027)
    assert caplog.text and EMAIL not in caplog.text and EMAIL.lower() not in caplog.text


def test_fixtures_hold_no_email() -> None:
    for path in FIXTURES.iterdir():
        assert "@" not in path.read_text(encoding="utf-8"), path.name
