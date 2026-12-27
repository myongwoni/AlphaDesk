import datetime as dt
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from alpha_desk.adapters.goldapi import MIN_INTERVAL, GoldApiAdapter
from alpha_desk.adapters.http import RETRY_DELAYS
from alpha_desk.config import Config
from alpha_desk.domain import AuthError, FormatChangedError, MacroPoint, TemporaryError
from tests import adapter_contract as contract

FIXTURES = Path(__file__).parent / "fixtures" / "goldapi"
API_KEY = "GOLDKEY-FOR-TEST"
# 표본은 12-17(목)부터 12-27(일)까지 11행이다. 12-27은 받은 날이라 진행 중인 행이다
NOW = dt.datetime(2026, 12, 27, 1, 41, tzinfo=dt.UTC)
START = dt.date(2026, 12, 17)
END = dt.date(2026, 12, 27)

Respond = Callable[[httpx.Request], httpx.Response]


def _sample(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _always(payload: Any, status: int = 200) -> Respond:
    return lambda _request: httpx.Response(status, json=payload)


class FakeGoldApi:
    """가짜 gold-api. `respond`가 없으면 주소에 맞는 표본을 준다."""

    def __init__(self, respond: Respond | None = None) -> None:
        self.respond = respond
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.now = NOW

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET" and request.url.host == "api.gold-api.com"
        if self.respond:
            return self.respond(request)
        name = "history_10d" if request.url.path == "/history" else "price_XAU"
        return httpx.Response(200, content=(FIXTURES / f"{name}.json").read_bytes())

    def adapter(self, api_key: str | None = API_KEY) -> GoldApiAdapter:
        config = Config(_env_file=None, db_path="unused.db", goldapi_api_key=api_key)
        return GoldApiAdapter(
            config,
            transport=httpx.MockTransport(self),
            sleep=self.sleeps.append,
            now=lambda: self.now,
        )


def _gold(server: FakeGoldApi, start: dt.date = START, end: dt.date = END) -> list[MacroPoint]:
    return server.adapter().macro_points("XAU", start, end)


# --- 계약 테스트(어댑터 명세 7절). 연속 조회는 없어 해당하지 않는다 ---


def test_contract_normal() -> None:
    server = FakeGoldApi()
    # 11행에서 주말 4일(12-19, 12-20, 12-26, 12-27)을 뺀 7일이다. 12-27은 오늘이기도 하다
    points = contract.check_normal(lambda: _gold(server), MacroPoint, 7)
    assert points[0] == MacroPoint(date=dt.date(2026, 12, 17), value=3683.965526)
    assert points[-1] == MacroPoint(date=dt.date(2026, 12, 25), value=3637.031243)
    assert len(server.requests) == 1  # 한 번의 수집은 요청 한 번이다


def test_contract_missing_field() -> None:
    rows = _sample("history_10d")
    del rows[4]["avg_price"]  # 12-21(월)
    error = contract.check_missing_field(lambda: _gold(FakeGoldApi(_always(rows))))
    assert "avg_price" in error.cause
    assert error.adapter == "goldapi" and error.operation == "macro_points"
    assert error.raw_response is not None and "2026-12-21" in error.raw_response


def test_contract_temporary() -> None:
    server = FakeGoldApi(_always({"error": "x"}, 503))
    error = contract.check_temporary(lambda: _gold(server), lambda: len(server.requests))
    assert "HTTP 503" in error.cause


def test_contract_auth() -> None:
    server = FakeGoldApi(_always(_sample("error_401"), 401))
    error = contract.check_auth(lambda: _gold(server))
    assert error.cause == "HTTP 401" and "Invalid API key" in (error.raw_response or "")
    assert len(server.requests) == 1 and server.sleeps == []  # 다시 부르지 않는다


def test_contract_empty() -> None:
    contract.check_empty(lambda: _gold(FakeGoldApi(_always([]))))


# --- 요청 ---


def test_macro_points_sends_utc_day_range_and_key_header() -> None:
    server = FakeGoldApi()
    server.adapter().macro_points("XAU", dt.date(2026, 12, 21), dt.date(2026, 12, 23))
    request = server.requests[0]
    assert request.url.path == "/history"
    assert dict(request.url.params) == {
        "symbol": "XAU",
        "startTimestamp": "1797811200",  # 2026-12-21 00:00:00 UTC
        "endTimestamp": "1798070399",  # 2026-12-23 23:59:59 UTC
        "groupBy": "day",
        "aggregation": "avg",
        "orderBy": "asc",
    }
    assert request.headers["x-api-key"] == API_KEY
    assert API_KEY not in str(request.url)


def test_macro_points_start_after_end_does_not_call() -> None:
    server = FakeGoldApi()
    assert _gold(server, END, START) == []
    assert server.requests == []


# --- 변환 ---


def test_macro_points_drop_weekend_rows() -> None:
    dates = [point.date for point in _gold(FakeGoldApi())]
    assert dates == [dt.date(2026, 12, day) for day in (17, 18, 21, 22, 23, 24, 25)]


def test_macro_points_drop_unfinished_today_row() -> None:
    server = FakeGoldApi()
    server.now = dt.datetime(2026, 12, 24, 23, 59, tzinfo=dt.UTC)  # 12-24(목)이 진행 중이다
    assert _gold(server)[-1].date == dt.date(2026, 12, 23)
    server.now = dt.datetime(2026, 12, 25, 0, 0, tzinfo=dt.UTC)  # 12-24가 끝났다
    assert _gold(server)[-1] == MacroPoint(date=dt.date(2026, 12, 24), value=3638.866005)


def test_macro_points_today_is_utc_not_local() -> None:
    server = FakeGoldApi()
    # 한국시간으로는 12-25 08:00이지만 UTC로는 아직 12-24다
    server.now = dt.datetime(2026, 12, 25, 8, 0, tzinfo=dt.timezone(dt.timedelta(hours=9)))
    assert _gold(server)[-1].date == dt.date(2026, 12, 23)


def test_macro_points_drop_rows_out_of_range_and_duplicates() -> None:
    rows = _sample("history_10d")
    rows = [*reversed(rows), rows[5]]  # 역순에 12-22 행을 한 번 더
    points = _gold(FakeGoldApi(_always(rows)), dt.date(2026, 12, 22), dt.date(2026, 12, 23))
    assert points == [
        MacroPoint(date=dt.date(2026, 12, 22), value=3598.8476),
        MacroPoint(date=dt.date(2026, 12, 23), value=3602.521405),
    ]


def test_macro_points_ignore_values_of_dropped_rows() -> None:
    # 주말(12-19), 오늘(12-27), 기간 밖(12-17) 행의 값이 깨져 있어도 남은 행은 받는다
    rows = _sample("history_10d")
    days = {row["day"][:10]: row for row in rows}
    days["2026-12-19"]["avg_price"] = ""
    days["2026-12-27"]["avg_price"] = "0"
    del days["2026-12-17"]["avg_price"]
    points = _gold(FakeGoldApi(_always(rows)), dt.date(2026, 12, 18), END)
    assert [point.date.day for point in points] == [18, 21, 22, 23, 24, 25]


@pytest.mark.parametrize(
    ("price", "cause"),
    [
        ("", "avg_price 값을 숫자로 읽을 수 없습니다: ''"),
        ("abc", "avg_price 값을 숫자로 읽을 수 없습니다: 'abc'"),
        ("-1", "avg_price 값이 가격이 아닙니다: '-1'"),
    ],
)
def test_macro_points_bad_value_of_kept_row_is_format_changed(price: str, cause: str) -> None:
    rows = _sample("history_10d")
    rows[4]["avg_price"] = price  # 12-21(월)
    with pytest.raises(FormatChangedError) as info:
        _gold(FakeGoldApi(_always(rows)))
    assert info.value.cause == cause


# --- 오류 ---


def test_rate_limit_raises_temporary_without_retry() -> None:
    server = FakeGoldApi(_always({"error": "Rate limit exceeded"}, 429))
    with pytest.raises(TemporaryError) as info:
        _gold(server)
    assert "429" in info.value.cause and "Rate limit" in (info.value.raw_response or "")
    assert len(server.requests) == 1 and server.sleeps == []  # 한도를 더 쓰지 않는다


def test_forbidden_raises_auth() -> None:
    with pytest.raises(AuthError):
        _gold(FakeGoldApi(_always({"error": "x"}, 403)))


def test_server_error_recovers_on_retry() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        if len(server.requests) == 1:
            return httpx.Response(500)
        return httpx.Response(200, json=_sample("history_10d"))

    server = FakeGoldApi(respond)
    assert len(_gold(server)) == 7
    # 가짜 시계가 없어 재시도 뒤의 호출 간격만큼 한 번 더 쉴 수 있다
    assert len(server.requests) == 2 and server.sleeps[0] == RETRY_DELAYS[0]


def test_network_error_retries_then_temporary() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("연결 실패", request=request)

    server = FakeGoldApi(respond)
    contract.check_temporary(lambda: _gold(server), lambda: len(server.requests))


@pytest.mark.parametrize(
    "payload",
    [
        {"error": "Invalid symbol"},  # 목록이 아니다
        ["2026-12-23"],  # 행이 객체가 아니다
        [{"day": "2026-12-23", "avg_price": "3602.5"}],  # 날짜 형식이 다르다
        [{"day": "2026-12-23 00:00:00", "avg_price": 3602.5}],  # 값이 문자열이 아니다
        [{"day": "2026-12-23 00:00:00", "avg_price": "n/a"}],
        [{"day": "2026-12-23 00:00:00", "avg_price": "nan"}],
        [{"day": "2026-12-23 00:00:00", "avg_price": "0"}],
        [{"day": "2026-12-23 00:00:00", "max_price": "3602.5"}],  # 다른 집계가 왔다
    ],
)
def test_unexpected_shape_raises_format_changed(payload: Any) -> None:
    server = FakeGoldApi(_always(payload))
    with pytest.raises(FormatChangedError):
        _gold(server)
    assert len(server.requests) == 1


@pytest.mark.parametrize("status", [400, 404])
def test_other_http_status_raises_format_changed(status: int) -> None:
    with pytest.raises(FormatChangedError) as info:
        _gold(FakeGoldApi(_always({"error": "x"}, status)))
    assert info.value.cause == f"HTTP {status}"


def test_non_json_body_raises_format_changed() -> None:
    server = FakeGoldApi(lambda _request: httpx.Response(200, text="<html>점검 중</html>"))
    with pytest.raises(FormatChangedError) as info:
        _gold(server)
    assert "JSON" in info.value.cause


# --- 키 ---


def test_missing_key_is_unavailable_and_raises_auth_without_calling() -> None:
    server = FakeGoldApi()
    adapter = server.adapter(api_key=None)
    assert adapter.available() is False
    with pytest.raises(AuthError):
        adapter.macro_points("XAU", START, END)
    assert server.requests == []


def test_available_with_key() -> None:
    adapter = FakeGoldApi().adapter()
    assert adapter.available() is True and adapter.name == "goldapi"


@pytest.mark.parametrize("status", [401, 429, 503, 404, 200])
def test_api_key_is_not_left_in_errors_and_logs(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    # 서버가 받은 키를 본문에 되돌려 주는 경우까지 본다
    server = FakeGoldApi(_always({"error": f"bad key {API_KEY}"}, status))
    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises((AuthError, TemporaryError, FormatChangedError)) as info,
    ):
        _gold(server)
    error = info.value
    assert server.requests[0].headers["x-api-key"] == API_KEY
    for text in (str(error), error.cause, error.raw_response or "", caplog.text):
        assert API_KEY not in text


def test_network_error_log_has_no_key(caplog: pytest.LogCaptureFixture) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"연결 실패 {request.headers['x-api-key']}", request=request)

    with caplog.at_level(logging.DEBUG), pytest.raises(TemporaryError) as info:
        _gold(FakeGoldApi(respond))
    assert "연결 실패" in caplog.text
    assert API_KEY not in caplog.text and API_KEY not in str(info.value)


def test_fixtures_have_no_key_fields() -> None:
    for path in FIXTURES.glob("*.json"):
        assert "key" not in path.read_text(encoding="utf-8").lower().replace("invalid api key", "")


# --- 점검 ---


@pytest.mark.parametrize("api_key", [API_KEY, None])
def test_check_calls_price_once_without_key(api_key: str | None) -> None:
    server = FakeGoldApi()
    server.adapter(api_key=api_key).check()
    assert [request.url.path for request in server.requests] == ["/price/XAU"]
    assert "x-api-key" not in server.requests[0].headers
    assert not server.requests[0].url.query


@pytest.mark.parametrize(
    "edit",
    [
        lambda payload: payload.pop("price"),
        lambda payload: payload.update(price="3636.98"),
        lambda payload: payload.update(price=0),
        lambda payload: payload.update(symbol="XAG"),
    ],
)
def test_check_unexpected_shape_raises_format_changed(
    edit: Callable[[dict[str, Any]], Any],
) -> None:
    payload = _sample("price_XAU")
    edit(payload)
    with pytest.raises(FormatChangedError) as info:
        FakeGoldApi(_always(payload)).adapter().check()
    assert info.value.operation == "check"


def test_check_rate_limit_raises_temporary_without_retry() -> None:
    server = FakeGoldApi(_always({"error": "x"}, 429))
    with pytest.raises(TemporaryError):
        server.adapter().check()
    assert len(server.requests) == 1


def test_calls_keep_min_interval() -> None:
    server = FakeGoldApi()
    adapter = server.adapter()
    adapter.check()
    adapter.check()
    # 가짜 시계가 없어 두 번째 호출 앞에서 간격 이하로 쉬는지만 본다
    assert len(server.sleeps) == 1 and 0 < server.sleeps[0] <= MIN_INTERVAL
