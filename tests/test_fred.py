import datetime as dt
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from alpha_desk.adapters.fred import FredAdapter
from alpha_desk.adapters.http import MASK, RETRY_DELAYS
from alpha_desk.config import Config
from alpha_desk.domain import (
    AuthError,
    Event,
    EventCategory,
    FormatChangedError,
    MacroPoint,
    Region,
    TemporaryError,
)
from tests import adapter_contract as contract

FIXTURES = Path(__file__).parent / "fixtures" / "fred"
API_KEY = "fredkeyfortest0123456789abcdef00"
NOW = dt.datetime(2026, 12, 27, 3, 0, tzinfo=dt.UTC)
RATE_START, RATE_END = dt.date(2026, 12, 8), dt.date(2026, 12, 27)
CPI_START, CPI_END = dt.date(2025, 8, 1), dt.date(2026, 12, 27)
YEAR_START, YEAR_END = dt.date(2026, 1, 1), dt.date(2026, 12, 31)
RETAIL = {
    "key": "retail",
    "title": "미국 소매판매",
    "adapter": "fred",
    "source_code": "9",
    "importance": "normal",
    "related": ["US_BOND_10Y"],
    "note": "한국시간 22:30 (서머타임 21:30)",
}
# 표본이 없는 발표(가짜 FRED가 빈 일정을 준다)
OTHER = RETAIL | {"key": "ppi", "title": "미국 생산자물가", "source_code": "46"}

Respond = Callable[[httpx.Request], httpx.Response | None]


def _sample(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _fixture_name(request: httpx.Request) -> str:
    query = request.url.params
    if request.url.path.endswith("/series/observations"):
        return f"obs_{query['series_id']}"
    assert request.url.path.endswith("/release/dates")
    return f"release_dates_{query['release_id']}"


class FakeFred:
    """가짜 FRED. `respond`가 응답을 주지 않으면 표본을 준다.

    표본이 없는 시리즈는 실제처럼 HTTP 400을, 표본이 없는 발표는 빈 일정을 준다.
    """

    def __init__(self, respond: Respond | None = None) -> None:
        self.respond = respond
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.now = NOW

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET" and request.url.host == "api.stlouisfed.org"
        response = self.respond(request) if self.respond else None
        if response is not None:
            return response
        path = FIXTURES / f"{_fixture_name(request)}.json"
        if path.exists():
            return httpx.Response(200, content=path.read_bytes())
        if request.url.path.endswith("/release/dates"):
            return httpx.Response(200, json=_sample("release_dates_empty"))
        return httpx.Response(400, json=_sample("error_noseries"))

    def adapter(
        self, api_key: str | None = API_KEY, releases: list[dict[str, Any]] | None = None
    ) -> FredAdapter:
        config = Config(_env_file=None, db_path="unused.db", fred_api_key=api_key)
        return FredAdapter(
            config,
            releases=[RETAIL] if releases is None else releases,
            transport=httpx.MockTransport(self),
            sleep=self.sleeps.append,
            now=lambda: self.now,
        )

    def queries(self) -> list[dict[str, str]]:
        return [dict(request.url.params) for request in self.requests]


def _always(payload: Any, status: int = 200) -> Respond:
    return lambda _request: httpx.Response(status, json=payload)


def _edited(edit: Callable[[dict[str, Any]], None]) -> Respond:
    """표본을 고쳐서 주는 응답 함수."""

    def respond(request: httpx.Request) -> httpx.Response:
        payload = _sample(_fixture_name(request))
        edit(payload)
        return httpx.Response(200, json=payload)

    return respond


# --- 계약 테스트: 거시지표와 이벤트 ---


@dataclass(frozen=True)
class Target:
    """계약 테스트를 적용할 대상 하나."""

    item_type: type
    fetch: Callable[[FredAdapter], list[Any]]
    count: int  # 표본 전체를 받았을 때의 건수
    rows: str  # 응답에서 행 목록이 든 항목
    required: tuple[str, ...]  # 빼면 `FormatChangedError`가 나야 하는 항목
    empty: str  # 빈 응답 표본


TARGETS = {
    "macro_points": Target(
        MacroPoint,
        lambda adapter: adapter.macro_points("DFEDTARU", RATE_START, RATE_END),
        19,
        "observations",
        ("date", "value"),
        "obs_empty",
    ),
    "events": Target(
        Event,
        lambda adapter: adapter.events(YEAR_START, YEAR_END),
        14,
        "release_dates",
        ("date",),
        "release_dates_empty",
    ),
}


@pytest.fixture(params=list(TARGETS))
def target(request: pytest.FixtureRequest) -> Target:
    return TARGETS[request.param]


def _call(server: FakeFred, target: Target) -> contract.Call:
    adapter = server.adapter()
    return lambda: target.fetch(adapter)


def test_contract_normal(target: Target) -> None:
    server = FakeFred()
    contract.check_normal(_call(server, target), target.item_type, target.count)
    assert len(server.requests) == 1  # 한 번에 받는다
    query = server.queries()[0]
    assert query["api_key"] == API_KEY and query["file_type"] == "json"


def test_contract_missing_field(target: Target) -> None:
    for field in target.required:

        def drop(payload: dict[str, Any], field: str = field) -> None:
            payload[target.rows][1].pop(field)

        error = contract.check_missing_field(_call(FakeFred(_edited(drop)), target))
        assert field in error.cause and error.adapter == "fred"
        assert error.raw_response


@pytest.mark.parametrize("status", [429, 500, 503])
def test_contract_temporary(target: Target, status: int) -> None:
    server = FakeFred(lambda _request: httpx.Response(status, text="Too Many Requests"))
    contract.check_temporary(_call(server, target), lambda: len(server.requests))
    # 호출 간격(0.5초)을 맞추느라 쉰 것은 빼고 재시도 사이에 쉰 시간만 본다
    assert [seconds for seconds in server.sleeps if seconds >= 1] == list(RETRY_DELAYS)


@pytest.mark.parametrize("name", ["error_badkey", "error_badkey_short"])
def test_contract_auth(target: Target, name: str) -> None:
    server = FakeFred(_always(_sample(name), 400))
    error = contract.check_auth(_call(server, target))
    assert "HTTP 400" in error.cause and "api_key" in error.cause
    assert len(server.requests) == 1  # 재시도하지 않는다


def test_contract_empty(target: Target) -> None:
    contract.check_empty(_call(FakeFred(_always(_sample(target.empty))), target))


def test_bad_request_without_api_key_is_format_changed(target: Target) -> None:
    server = FakeFred(_always(_sample("error_noseries"), 400))
    error = contract.check_missing_field(_call(server, target))
    assert "The series does not exist" in error.cause
    assert len(server.requests) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_forbidden_is_auth(target: Target, status: int) -> None:
    server = FakeFred(lambda _request: httpx.Response(status, text="denied"))
    contract.check_auth(_call(server, target))


def test_other_status_is_format_changed(target: Target) -> None:
    server = FakeFred(lambda _request: httpx.Response(404, text="<html>Not Found</html>"))
    error = contract.check_missing_field(_call(server, target))
    assert error.cause == "HTTP 404"


@pytest.mark.parametrize("body", ["<html>오류</html>", "[]"])
def test_non_object_response_is_format_changed(target: Target, body: str) -> None:
    server = FakeFred(lambda _request: httpx.Response(200, text=body))
    error = contract.check_missing_field(_call(server, target))
    assert "JSON 객체" in error.cause


def test_missing_rows_is_format_changed(target: Target) -> None:
    def drop(payload: dict[str, Any]) -> None:
        payload.pop(target.rows)

    error = contract.check_missing_field(_call(FakeFred(_edited(drop)), target))
    assert target.rows in error.cause


def test_non_object_row_is_format_changed(target: Target) -> None:
    def break_row(payload: dict[str, Any]) -> None:
        payload[target.rows][0] = "2026-12-08"

    contract.check_missing_field(_call(FakeFred(_edited(break_row)), target))


def test_bad_date_is_format_changed(target: Target) -> None:
    def break_date(payload: dict[str, Any]) -> None:
        payload[target.rows][0]["date"] = "2026/12/08"

    error = contract.check_missing_field(_call(FakeFred(_edited(break_date)), target))
    assert "date" in error.cause


def test_missing_key_raises_auth_without_calling(target: Target) -> None:
    server = FakeFred()
    adapter = server.adapter(api_key=None)
    assert adapter.available() is False
    with pytest.raises(AuthError, match="설정되지 않았습니다"):
        target.fetch(adapter)
    with pytest.raises(AuthError):
        adapter.check()
    assert server.requests == []


def test_start_after_end_returns_empty_without_calling(target: Target) -> None:
    server = FakeFred()
    adapter = server.adapter()
    assert adapter.macro_points("DFEDTARU", RATE_END, RATE_START) == []
    assert adapter.events(YEAR_END, YEAR_START) == []
    assert server.requests == []


def test_available_with_key() -> None:
    assert FakeFred().adapter().available() is True
    assert FakeFred().adapter().name == "fred"


# --- 비밀값 ---


def test_api_key_is_masked_in_errors_and_logs(
    target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if len(server.requests) <= 1:
            # httpx의 오류 문구에 주소가 섞이는 경우
            raise httpx.ConnectError(f"{request.url} 연결 실패", request=request)
        # 주소를 되돌려 주는 오류 문구. 주소에 `api_key`가 있어 인증 오류로 분류된다
        payload = {"error_code": 400, "error_message": f"Bad Request. {request.url}"}
        return httpx.Response(400, json=payload)

    server = FakeFred(respond)
    with caplog.at_level(logging.DEBUG), pytest.raises(AuthError) as info:
        target.fetch(server.adapter())
    error = info.value
    assert API_KEY in str(server.requests[0].url)  # 인증키는 주소로 간다
    for text in (str(error), error.cause, error.raw_response or "", caplog.text):
        assert API_KEY not in text
    assert MASK in error.cause and MASK in (error.raw_response or "")
    # 재시도 로그에는 원인이 남되 주소의 인증키는 가려진다
    assert "연결 실패" in caplog.text and MASK in caplog.text


def test_api_key_is_masked_after_retries(target: Target) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"{request.url} 연결 실패", request=request)

    with pytest.raises(TemporaryError) as info:
        target.fetch(FakeFred(respond).adapter())
    assert API_KEY not in str(info.value) and MASK in info.value.cause


def test_fixtures_have_no_key_or_request_url() -> None:
    for path in FIXTURES.iterdir():
        text = path.read_text(encoding="utf-8")
        assert "api_key=" not in text and "api.stlouisfed.org" not in text


# --- 거시지표 ---


def test_macro_points_daily_values() -> None:
    server = FakeFred()
    points = server.adapter().macro_points("DFEDTARU", RATE_START, RATE_END)
    assert points[0] == MacroPoint(date=dt.date(2026, 12, 8), value=4.0)
    assert points[2] == MacroPoint(date=dt.date(2026, 12, 10), value=4.25)  # 값이 바뀐 날
    assert points[-1] == MacroPoint(date=dt.date(2026, 12, 26), value=4.25)
    # 주말에도 행이 있다(12-12 토, 12-13 일)
    assert {dt.date(2026, 12, 12), dt.date(2026, 12, 13)} <= {point.date for point in points}
    query = server.queries()[0]
    assert server.requests[0].url.path == "/fred/series/observations"
    assert query["series_id"] == "DFEDTARU"
    assert (query["observation_start"], query["observation_end"]) == ("2026-12-08", "2026-12-27")


def test_macro_points_monthly_values_skip_missing() -> None:
    points = FakeFred().adapter().macro_points("CPIAUCSL", CPI_START, CPI_END)
    dates = [point.date for point in points]
    assert len(points) == 15  # 16행 가운데 결측 1행을 뺀다
    assert all(date.day == 1 for date in dates)  # 월간은 그달 1일
    assert dt.date(2025, 10, 1) not in dates  # 값이 `"."`인 달
    assert dt.date(2025, 9, 1) in dates and dt.date(2025, 11, 1) in dates
    # 지수를 받은 그대로 돌려준다(전년 대비 계산은 화면에서 한다)
    assert points[-1] == MacroPoint(date=dt.date(2026, 11, 1), value=337.196)


def test_macro_points_dedupes_and_sorts() -> None:
    def shuffle(payload: dict[str, Any]) -> None:
        rows = payload["observations"]
        payload["observations"] = [*reversed(rows), rows[0]]

    points = FakeFred(_edited(shuffle)).adapter().macro_points("DFEDTARU", RATE_START, RATE_END)
    assert len(points) == 19
    assert [point.date for point in points] == sorted(point.date for point in points)


@pytest.mark.parametrize("value", ["abc", "", "nan", "inf", None, 4.25])
def test_macro_points_bad_value_is_format_changed(value: Any) -> None:
    def break_value(payload: dict[str, Any]) -> None:
        payload["observations"][0]["value"] = value

    with pytest.raises(FormatChangedError, match="value"):
        FakeFred(_edited(break_value)).adapter().macro_points("DFEDTARU", RATE_START, RATE_END)


def test_macro_points_daily_rows_out_of_range_are_dropped() -> None:
    # 표본은 12-08부터 12-26까지다. 12-10~12-20만 요청하면 그 밖의 행은 버린다
    start, end = dt.date(2026, 12, 10), dt.date(2026, 12, 20)
    points = FakeFred().adapter().macro_points("DFEDTARU", start, end)
    assert [point.date for point in points] == [dt.date(2026, 12, day) for day in range(10, 21)]


def test_macro_points_monthly_keeps_row_of_start_month() -> None:
    # 월간은 시작일이 든 달의 1일 행을 돌려준다. 그 앞 달과 종료일 뒤의 행은 버린다
    points = (
        FakeFred().adapter().macro_points("CPIAUCSL", dt.date(2026, 3, 15), dt.date(2026, 9, 30))
    )
    assert [point.date for point in points] == [dt.date(2026, month, 1) for month in range(3, 10)]


@pytest.mark.parametrize("name", ["macro_points", "events"])
def test_truncated_rows_are_format_changed(name: str) -> None:
    target = TARGETS[name]

    def cut(payload: dict[str, Any]) -> None:
        payload[target.rows] = payload[target.rows][:5]

    error = contract.check_missing_field(_call(FakeFred(_edited(cut)), target))
    assert f"전체 {target.count}행 가운데 5행만 왔습니다" in error.cause


def test_macro_points_unknown_series_is_format_changed() -> None:
    server = FakeFred()
    with pytest.raises(FormatChangedError, match="series does not exist"):
        server.adapter().macro_points("NOSUCHSERIES", RATE_START, RATE_END)
    assert len(server.requests) == 1


# --- 이벤트 ---


def test_events_converts_release_dates() -> None:
    server = FakeFred()
    events = server.adapter().events(YEAR_START, YEAR_END)
    assert events[0] == Event(
        source_id="retail:2026-01-14",
        date=dt.date(2026, 1, 14),
        region=Region.US,
        category=EventCategory.DATA,
        title="미국 소매판매",
        symbol=None,
        note=None,  # 기본 메모는 수집기가 설정에서 채운다
    )
    assert events[-1].source_id == "retail:2026-12-16"
    assert server.requests[0].url.path == "/fred/release/dates"
    query = server.queries()[0]
    assert query["release_id"] == "9"
    assert query["include_release_dates_with_no_data"] == "true"
    assert (query["realtime_start"], query["realtime_end"]) == ("2026-01-01", "2026-12-31")


def test_events_keeps_only_dates_in_range() -> None:
    events = FakeFred().adapter().events(dt.date(2026, 4, 1), dt.date(2026, 4, 30))
    assert [event.date for event in events] == [dt.date(2026, 4, 1), dt.date(2026, 4, 21)]


def test_events_empty_schedule_returns_empty() -> None:
    # 2026-12-27에 앞날 일정이 0건이었다
    server = FakeFred(_always(_sample("release_dates_empty")))
    assert server.adapter().events(dt.date(2026, 12, 28), dt.date(2027, 3, 27)) == []
    assert len(server.requests) == 1


def test_events_without_releases_does_not_call() -> None:
    server = FakeFred()
    assert server.adapter(releases=[]).events(YEAR_START, YEAR_END) == []
    assert server.requests == []


def test_events_uses_only_own_releases() -> None:
    server = FakeFred()
    releases = [RETAIL | {"key": "cpi", "adapter": "bls"}, RETAIL, OTHER]
    events = server.adapter(releases=releases).events(YEAR_START, YEAR_END)
    assert [query["release_id"] for query in server.queries()] == ["9", "46"]
    assert len(events) == 14 and {event.title for event in events} == {"미국 소매판매"}


def test_events_merges_releases_sorted_by_date() -> None:
    def respond(request: httpx.Request) -> httpx.Response | None:
        if request.url.params["release_id"] == "46":
            return httpx.Response(200, content=(FIXTURES / "release_dates_9.json").read_bytes())
        return None

    events = FakeFred(respond).adapter(releases=[RETAIL, OTHER]).events(YEAR_START, YEAR_END)
    assert len(events) == 28
    assert [event.source_id for event in events[:2]] == ["ppi:2026-01-14", "retail:2026-01-14"]
    assert [event.date for event in events] == sorted(event.date for event in events)


def test_events_ignores_symbols() -> None:
    events = FakeFred().adapter().events(YEAR_START, YEAR_END, ["AAPL"])
    assert len(events) == 14 and all(event.symbol is None for event in events)


@pytest.mark.parametrize("field", ["key", "title", "source_code"])
def test_events_release_without_field_raises(field: str) -> None:
    server = FakeFred()
    # 발표 목록은 받을 때(만들 때와 `set_releases`) 확인한다
    with pytest.raises(ValueError, match=field):
        server.adapter(releases=[RETAIL | {field: ""}])
    adapter = server.adapter()
    with pytest.raises(ValueError, match=field):
        adapter.set_releases([RETAIL | {field: ""}])
    assert server.requests == []


def test_set_releases_picks_own_share() -> None:
    server = FakeFred()
    adapter = server.adapter(releases=[])
    adapter.set_releases([RETAIL | {"key": "cpi", "adapter": "bls"}, RETAIL | {"adapter": "fred"}])
    events = adapter.events(YEAR_START, YEAR_END)
    assert [query["release_id"] for query in server.queries()] == ["9"]
    assert len(events) == 14 and {event.source_id.split(":")[0] for event in events} == {"retail"}


# --- 점검 ---


def test_check_calls_observations_once_for_last_thirty_days() -> None:
    server = FakeFred()
    server.adapter().check()
    assert len(server.requests) == 1
    query = server.queries()[0]
    assert query["series_id"] == "DFEDTARU"
    assert (query["observation_start"], query["observation_end"]) == ("2026-11-27", "2026-12-27")


def test_check_without_values_is_format_changed() -> None:
    with pytest.raises(FormatChangedError, match="최근 30일 값이 없습니다") as info:
        FakeFred(_always(_sample("obs_empty"))).adapter().check()
    assert info.value.operation == "check"


def test_check_raises_on_auth_and_format() -> None:
    with pytest.raises(AuthError):
        FakeFred(_always(_sample("error_badkey"), 400)).adapter().check()
    broken = _sample("obs_DFEDTARU")
    broken["observations"][0].pop("value")
    with pytest.raises(FormatChangedError, match="value"):
        FakeFred(_always(broken)).adapter().check()
