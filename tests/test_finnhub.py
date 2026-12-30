import datetime as dt
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from operator import attrgetter
from pathlib import Path
from typing import Any

import httpx
import pytest

from alpha_desk.adapters.finnhub import HOUR_NOTES, MIN_INTERVAL, FinnhubAdapter
from alpha_desk.adapters.http import MASK, RETRY_DELAYS
from alpha_desk.config import Config
from alpha_desk.domain import (
    AuthError,
    Event,
    EventCategory,
    FormatChangedError,
    NewsItem,
    Region,
    TemporaryError,
)
from tests import adapter_contract as contract

FIXTURES = Path(__file__).parent / "fixtures" / "finnhub"
API_KEY = "finnhubkeyfortest0123456789abcdef"
NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)
SINCE = dt.datetime(2026, 12, 27, 0, 0, tzinfo=dt.UTC)
START, END = dt.date(2026, 12, 30), dt.date(2027, 12, 31)

Respond = Callable[[httpx.Request], httpx.Response | None]


def _sample(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _fixture_name(request: httpx.Request) -> str:
    symbol = request.url.params["symbol"]
    if request.url.path.endswith("/company-news"):
        return f"news_{symbol}"
    assert request.url.path.endswith("/calendar/earnings")
    return f"earnings_{symbol}"


class FakeFinnhub:
    """가짜 Finnhub. `respond`가 응답을 주지 않으면 표본을 준다.

    표본이 없는 종목은 실제처럼 HTTP 200에 빈 목록을 준다.
    """

    def __init__(self, respond: Respond | None = None) -> None:
        self.respond = respond
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.now = NOW

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET" and request.url.host == "finnhub.io"
        assert request.url.path.startswith("/api/v1/")
        response = self.respond(request) if self.respond else None
        if response is not None:
            return response
        path = FIXTURES / f"{_fixture_name(request)}.json"
        if path.exists():
            return httpx.Response(200, content=path.read_bytes())
        kind = _fixture_name(request).partition("_")[0]
        return httpx.Response(200, json=_sample(f"{kind}_empty"))

    def adapter(self, api_key: str | None = API_KEY) -> FinnhubAdapter:
        config = Config(_env_file=None, db_path="unused.db", finnhub_api_key=api_key)
        return FinnhubAdapter(
            config,
            transport=httpx.MockTransport(self),
            sleep=self.sleeps.append,
            now=lambda: self.now,
        )

    def queries(self) -> list[dict[str, str]]:
        return [dict(request.url.params) for request in self.requests]


def _always(payload: Any, status: int = 200) -> Respond:
    return lambda _request: httpx.Response(status, json=payload)


def _edited(edit: Callable[[Any], None]) -> Respond:
    """표본을 고쳐서 주는 응답 함수."""

    def respond(request: httpx.Request) -> httpx.Response:
        payload = _sample(_fixture_name(request))
        edit(payload)
        return httpx.Response(200, json=payload)

    return respond


def _rows(payload: Any) -> list[dict[str, Any]]:
    """표본의 행 목록. 뉴스는 응답이 곧 목록이고 실적 일정은 `earningsCalendar`에 있다."""
    return payload if isinstance(payload, list) else payload["earningsCalendar"]


# --- 계약 테스트: 뉴스와 실적 발표일 ---


@dataclass(frozen=True)
class Target:
    """계약 테스트를 적용할 대상 하나."""

    item_type: type
    fetch: Callable[[FinnhubAdapter], list[Any]]
    count: int  # 표본 전체를 받았을 때의 건수
    key: contract.Key  # 결과의 정렬 기준
    path: str
    required: tuple[str, ...]  # 빼면 `FormatChangedError`가 나야 하는 항목
    empty: str  # 빈 응답 표본


TARGETS = {
    "news": Target(
        NewsItem,
        lambda adapter: adapter.news("AAPL", SINCE),
        5,
        attrgetter("published_at", "url"),
        "/api/v1/company-news",
        ("datetime", "headline", "url"),
        "news_empty",
    ),
    "events": Target(
        Event,
        lambda adapter: adapter.events(START, END, ["AAPL"]),
        4,
        attrgetter("date", "source_id"),
        "/api/v1/calendar/earnings",
        ("symbol", "date", "year", "quarter"),
        "earnings_empty",
    ),
}


@pytest.fixture(params=list(TARGETS))
def target(request: pytest.FixtureRequest) -> Target:
    return TARGETS[request.param]


def _call(server: FakeFinnhub, target: Target) -> contract.Call:
    adapter = server.adapter()
    return lambda: target.fetch(adapter)


def test_contract_normal(target: Target) -> None:
    server = FakeFinnhub()
    contract.check_normal(_call(server, target), target.item_type, target.count, target.key)
    assert len(server.requests) == 1  # 한 번에 받는다
    request = server.requests[0]
    assert request.url.path == target.path
    # 키는 헤더로만 간다
    assert request.headers["X-Finnhub-Token"] == API_KEY
    assert API_KEY not in str(request.url)


def test_contract_missing_field(target: Target) -> None:
    for field in target.required:

        def drop(payload: Any, field: str = field) -> None:
            _rows(payload)[1].pop(field)

        error = contract.check_missing_field(_call(FakeFinnhub(_edited(drop)), target))
        assert field in error.cause and error.adapter == "finnhub"
        assert error.raw_response


@pytest.mark.parametrize("status", [429, 500, 503])
def test_contract_temporary(target: Target, status: int) -> None:
    server = FakeFinnhub(lambda _request: httpx.Response(status, text="API limit reached."))
    contract.check_temporary(_call(server, target), lambda: len(server.requests))
    # 호출 간격을 맞추느라 쉰 것(1.1초에 조금 못 미친다)은 빼고 재시도 사이에 쉰 시간만 본다
    assert [seconds for seconds in server.sleeps if seconds in RETRY_DELAYS] == list(RETRY_DELAYS)


def test_contract_auth(target: Target) -> None:
    server = FakeFinnhub(_always(_sample("error_badkey"), 401))
    error = contract.check_auth(_call(server, target))
    assert error.cause == "HTTP 401 Invalid API key"
    assert len(server.requests) == 1  # 재시도하지 않는다


def test_contract_empty(target: Target) -> None:
    contract.check_empty(_call(FakeFinnhub(_always(_sample(target.empty))), target))


def test_forbidden_is_auth(target: Target) -> None:
    server = FakeFinnhub(lambda _request: httpx.Response(403, text="denied"))
    error = contract.check_auth(_call(server, target))
    assert error.cause == "HTTP 403"


def test_other_status_is_format_changed(target: Target) -> None:
    server = FakeFinnhub(lambda _request: httpx.Response(404, text="<html>Not Found</html>"))
    error = contract.check_missing_field(_call(server, target))
    assert error.cause == "HTTP 404"
    assert len(server.requests) == 1


@pytest.mark.parametrize("body", ["<html>오류</html>", '{"error": "x"}', '"text"', "null"])
def test_wrong_shape_is_format_changed(target: Target, body: str) -> None:
    server = FakeFinnhub(lambda _request: httpx.Response(200, text=body))
    contract.check_missing_field(_call(server, target))


def test_news_object_response_is_format_changed() -> None:
    server = FakeFinnhub(_always(_sample("earnings_AAPL")))
    with pytest.raises(FormatChangedError, match="기사 목록"):
        server.adapter().news("AAPL", SINCE)


def test_events_list_response_is_format_changed() -> None:
    server = FakeFinnhub(_always(_sample("news_empty")))
    with pytest.raises(FormatChangedError, match="earningsCalendar"):
        server.adapter().events(START, END, ["AAPL"])


def test_non_object_row_is_format_changed(target: Target) -> None:
    def break_row(payload: Any) -> None:
        _rows(payload)[0] = "AAPL"

    contract.check_missing_field(_call(FakeFinnhub(_edited(break_row)), target))


def test_missing_key_raises_auth_without_calling(target: Target) -> None:
    server = FakeFinnhub()
    adapter = server.adapter(api_key=None)
    assert adapter.available() is False
    with pytest.raises(AuthError, match="설정되지 않았습니다"):
        target.fetch(adapter)
    with pytest.raises(AuthError):
        adapter.check()
    assert server.requests == []


def test_available_with_key() -> None:
    assert FakeFinnhub().adapter().available() is True
    assert FakeFinnhub().adapter(api_key="").available() is False
    assert FakeFinnhub().adapter().name == "finnhub"


# --- 비밀값 ---


def test_api_key_is_masked_in_errors_and_logs(
    target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if len(server.requests) <= 1:
            # httpx의 오류 문구에 키가 섞이는 경우
            raise httpx.ConnectError(f"{API_KEY} 연결 실패", request=request)
        # 보낸 키를 되돌려 주는 오류 응답
        return httpx.Response(401, json={"error": f"Invalid API key {API_KEY}"})

    server = FakeFinnhub(respond)
    with caplog.at_level(logging.DEBUG), pytest.raises(AuthError) as info:
        target.fetch(server.adapter())
    error = info.value
    for text in (str(error), error.cause, error.raw_response or "", caplog.text):
        assert API_KEY not in text
    assert MASK in error.cause and MASK in (error.raw_response or "")
    # 재시도 로그에는 원인이 남되 키는 가려진다
    assert "연결 실패" in caplog.text and MASK in caplog.text


def test_api_key_is_masked_after_retries(target: Target) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"{API_KEY} 연결 실패", request=request)

    with pytest.raises(TemporaryError) as info:
        target.fetch(FakeFinnhub(respond).adapter())
    assert API_KEY not in str(info.value) and MASK in info.value.cause


def test_api_key_is_masked_in_format_changed_raw(target: Target) -> None:
    def leak(payload: Any) -> None:
        row = _rows(payload)[0]
        row["memo"] = API_KEY
        row.pop(target.required[0])

    error = contract.check_missing_field(_call(FakeFinnhub(_edited(leak)), target))
    assert API_KEY not in (error.raw_response or "") and MASK in (error.raw_response or "")


def test_fixtures_have_no_key_or_request_header() -> None:
    for path in FIXTURES.iterdir():
        text = path.read_text(encoding="utf-8").lower()
        assert "x-finnhub-token" not in text and "token=" not in text


# --- 뉴스 ---


def test_news_converts_rows() -> None:
    server = FakeFinnhub()
    items = server.adapter().news("AAPL", SINCE)
    assert server.queries() == [{"symbol": "AAPL", "from": "2026-12-27", "to": "2026-12-30"}]
    assert items[0] == NewsItem(
        title="Apple's Next Earnings Cycle Could Surprise Wall Street",
        # 경유 주소를 그대로 둔다
        url="https://finnhub.io/api/news?id=83aadb29bac7f0331965118f6660fc48b5051b561ed52ad778c84bbaf745961f",
        publisher="SeekingAlpha",
        published_at=dt.datetime(2026, 12, 27, 7, 59, 12, tzinfo=dt.UTC),
        snippet="",  # 요약문이 빈 기사
    )
    # 문자 참조를 푼다
    assert items[1].title.startswith("S&P 500 Bounces Off")
    assert items[1].snippet.startswith("S&P 500 might breakout")
    assert items[-1].publisher == "Yahoo"
    assert items[-1].published_at == dt.datetime(2026, 12, 29, 23, 23, 53, tzinfo=dt.UTC)
    assert all(item.published_at.tzinfo is dt.UTC for item in items)


def test_news_since_boundary_is_inclusive() -> None:
    exact = dt.datetime(2026, 12, 28, 17, 9, 33, tzinfo=dt.UTC)  # 표본 넷째 기사의 게시 시각
    server = FakeFinnhub()
    adapter = server.adapter()
    assert len(adapter.news("AAPL", exact)) == 4
    assert len(adapter.news("AAPL", exact + dt.timedelta(seconds=1))) == 3
    # 날짜 인자는 `since`의 UTC 날짜다
    assert [query["from"] for query in server.queries()] == ["2026-12-28", "2026-12-28"]


def test_news_dates_are_utc() -> None:
    server = FakeFinnhub()
    server.now = dt.datetime(2026, 12, 31, 8, 30, tzinfo=dt.timezone(dt.timedelta(hours=9)))
    since = dt.datetime(2026, 12, 29, 5, 0, tzinfo=dt.timezone(dt.timedelta(hours=9)))
    items = server.adapter().news("AAPL", since)
    # 한국시간 29일 05시는 UTC 28일 20시, 31일 08시 반은 UTC 30일이다
    assert server.queries() == [{"symbol": "AAPL", "from": "2026-12-28", "to": "2026-12-30"}]
    assert len(items) == 3


def test_news_since_after_today_returns_empty_without_calling() -> None:
    server = FakeFinnhub()
    assert server.adapter().news("AAPL", NOW + dt.timedelta(days=1)) == []
    assert server.requests == []


def test_news_unknown_symbol_returns_empty() -> None:
    server = FakeFinnhub()
    assert server.adapter().news("ZZZZQ", SINCE) == []
    assert server.queries()[0]["symbol"] == "ZZZZQ"


def test_news_cleans_text() -> None:
    def edit(payload: Any) -> None:
        payload[0]["headline"] = "  Apple&#39;s  AT&amp;T\n deal "
        payload[0]["summary"] = "Line one.\n\nLine&nbsp;two &quot;quoted&quot;\t."
        payload[0]["source"] = None
        payload[1].pop("summary")

    items = FakeFinnhub(_edited(edit)).adapter().news("AAPL", SINCE)
    assert items[-1].title == "Apple's AT&T deal"
    assert items[-1].snippet == 'Line one. Line two "quoted" .'
    assert items[-1].publisher == ""
    assert items[-2].snippet == ""


@pytest.mark.parametrize("field", ["headline", "url"])
@pytest.mark.parametrize("value", ["", "   ", None])
def test_news_drops_rows_without_title_or_url(field: str, value: Any) -> None:
    def blank(payload: Any) -> None:
        payload[0][field] = value

    items = FakeFinnhub(_edited(blank)).adapter().news("AAPL", SINCE)
    assert len(items) == 4


def test_news_dedupes_by_url_and_sorts() -> None:
    def shuffle(payload: Any) -> None:
        payload.append(dict(payload[0]))
        payload.reverse()

    items = FakeFinnhub(_edited(shuffle)).adapter().news("AAPL", SINCE)
    assert len(items) == 5
    assert [item.published_at for item in items] == sorted(item.published_at for item in items)


@pytest.mark.parametrize("value", ["1798586633", 1798586633.5, True, None, 10**20])
def test_news_bad_datetime_is_format_changed(value: Any) -> None:
    def break_time(payload: Any) -> None:
        payload[0]["datetime"] = value

    with pytest.raises(FormatChangedError, match="datetime"):
        FakeFinnhub(_edited(break_time)).adapter().news("AAPL", SINCE)


# --- 실적 발표일 ---


def test_events_converts_rows() -> None:
    server = FakeFinnhub()
    events = server.adapter().events(START, END, ["AAPL"])
    assert server.queries() == [{"from": "2026-12-30", "to": "2027-12-31", "symbol": "AAPL"}]
    assert events[0] == Event(
        source_id="AAPL:2027:1",
        date=dt.date(2027, 1, 27),
        region=Region.US,
        category=EventCategory.EARNINGS,
        title="AAPL 실적 발표 (FY2027 Q1)",
        symbol="AAPL",
        note=None,
    )
    assert [event.source_id for event in events] == [
        "AAPL:2027:1",
        "AAPL:2027:2",
        "AAPL:2027:3",
        "AAPL:2027:4",
    ]
    assert events[-1].note == "장 마감 뒤"


def test_events_uses_fiscal_year_and_quarter() -> None:
    # JPM의 1월 발표는 회계연도 2026의 4분기다
    events = FakeFinnhub().adapter().events(START, END, ["JPM"])
    assert [(event.source_id, event.title, event.date) for event in events] == [
        ("JPM:2026:4", "JPM 실적 발표 (FY2026 Q4)", dt.date(2027, 1, 14))
    ]


@pytest.mark.parametrize(
    ("hour", "note"),
    [("bmo", "장 시작 전"), ("amc", "장 마감 뒤"), ("dmh", "장중"), ("", None), (None, None)],
)
def test_events_hour_note(hour: Any, note: str | None) -> None:
    def edit(payload: Any) -> None:
        payload["earningsCalendar"][0]["hour"] = hour

    events = FakeFinnhub(_edited(edit)).adapter().events(START, END, ["JPM"])
    assert events[0].note == note


def test_events_without_hour_field_has_no_note() -> None:
    def edit(payload: Any) -> None:
        payload["earningsCalendar"][0].pop("hour")

    assert FakeFinnhub(_edited(edit)).adapter().events(START, END, ["JPM"])[0].note is None
    assert set(HOUR_NOTES.values()) == {"장 시작 전", "장 마감 뒤", "장중"}


def test_events_calls_each_symbol_and_sorts_by_date() -> None:
    server = FakeFinnhub()
    events = server.adapter().events(START, END, ["AAPL", "ZZZZQ", "JPM", "AAPL", " "])
    # 종목마다 한 번씩 부르고 같은 종목은 한 번만 부른다
    assert [query["symbol"] for query in server.queries()] == ["AAPL", "ZZZZQ", "JPM"]
    assert [event.source_id for event in events][:2] == ["JPM:2026:4", "AAPL:2027:1"]
    assert len(events) == 5
    # 호출 사이에 간격(1.1초)을 둔다
    assert server.sleeps == [pytest.approx(MIN_INTERVAL, abs=0.05)] * 2


@pytest.mark.parametrize("symbols", [None, []])
def test_events_without_symbols_does_not_call(symbols: list[str] | None) -> None:
    server = FakeFinnhub()
    assert server.adapter().events(START, END, symbols) == []
    assert server.requests == []


def test_events_start_after_end_returns_empty_without_calling() -> None:
    server = FakeFinnhub()
    assert server.adapter().events(END, START, ["AAPL"]) == []
    assert server.requests == []


def test_events_drops_other_symbols_and_out_of_range() -> None:
    def edit(payload: Any) -> None:
        payload["earningsCalendar"][0]["symbol"] = "AAPL.MX"

    server = FakeFinnhub(_edited(edit))
    events = server.adapter().events(START, dt.date(2027, 6, 30), ["AAPL"])
    # 다른 종목의 행(4분기)과 기간 밖의 행(3분기)은 버린다
    assert [event.source_id for event in events] == ["AAPL:2027:1", "AAPL:2027:2"]


def test_events_same_source_id_keeps_last() -> None:
    def edit(payload: Any) -> None:
        payload["earningsCalendar"].append(
            {"symbol": "JPM", "date": "2027-01-15", "hour": "bmo", "quarter": 4, "year": 2026}
        )

    events = FakeFinnhub(_edited(edit)).adapter().events(START, END, ["JPM"])
    assert [(event.source_id, event.date, event.note) for event in events] == [
        ("JPM:2026:4", dt.date(2027, 1, 15), "장 시작 전")
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("date", "2027/01/14"),
        ("date", 20270114),
        ("year", "2026"),
        ("quarter", None),
        ("symbol", ""),
    ],
)
def test_events_bad_value_is_format_changed(field: str, value: Any) -> None:
    def edit(payload: Any) -> None:
        payload["earningsCalendar"][0][field] = value

    with pytest.raises(FormatChangedError, match=field):
        FakeFinnhub(_edited(edit)).adapter().events(START, END, ["JPM"])


def test_events_failure_of_one_symbol_raises() -> None:
    def respond(request: httpx.Request) -> httpx.Response | None:
        if request.url.params["symbol"] == "JPM":
            return httpx.Response(401, json=_sample("error_badkey"))
        return None

    with pytest.raises(AuthError):
        FakeFinnhub(respond).adapter().events(START, END, ["AAPL", "JPM"])


# --- 점검 ---


def test_check_calls_news_once_for_today() -> None:
    server = FakeFinnhub()
    server.adapter().check()
    assert server.requests[0].url.path == "/api/v1/company-news"
    assert server.queries() == [{"symbol": "AAPL", "from": "2026-12-30", "to": "2026-12-30"}]


def test_check_accepts_empty_day() -> None:
    FakeFinnhub(_always([])).adapter().check()


def test_check_raises_on_auth_and_format() -> None:
    with pytest.raises(AuthError):
        FakeFinnhub(_always(_sample("error_badkey"), 401)).adapter().check()
    with pytest.raises(FormatChangedError):
        FakeFinnhub(_always({"error": "x"})).adapter().check()
    with pytest.raises(FormatChangedError, match="datetime"):
        FakeFinnhub(_always([{"headline": "a", "url": "b"}])).adapter().check()
