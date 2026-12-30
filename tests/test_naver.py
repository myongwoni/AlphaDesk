import datetime as dt
import json
import logging
from collections.abc import Callable
from email.utils import format_datetime
from operator import attrgetter
from pathlib import Path
from typing import Any

import httpx
import pytest

from alpha_desk.adapters.http import MASK, RETRY_DELAYS
from alpha_desk.adapters.naver import NaverAdapter
from alpha_desk.config import Config
from alpha_desk.domain import AuthError, FormatChangedError, NewsItem, TemporaryError
from tests import adapter_contract as contract

FIXTURES = Path(__file__).parent / "fixtures" / "naver"
CLIENT_ID = "naverclientidfortest01"
CLIENT_SECRET = "naversecretfortest0123456789abcd"
KST = dt.timezone(dt.timedelta(hours=9))
NOW = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)  # 만든 기사 가운데 가장 최근의 게시 시각
LONG_AGO = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
BY_TIME = attrgetter("published_at", "url")
# 문서에 적힌 오류 본문의 두 가지 모양
GATEWAY_401 = {
    "error": {"errorCode": "200", "message": "Authentication Failed", "details": "Invalid key"}
}
SEARCH_ERROR = {"errorCode": "SE02", "errorMessage": "Invalid display value"}

Respond = Callable[[httpx.Request], httpx.Response | None]


def _sample() -> dict[str, Any]:
    return json.loads((FIXTURES / "news_samsung.json").read_text(encoding="utf-8"))


def _rows(count: int) -> list[dict[str, str]]:
    """만든 기사. `i`번째 기사는 `NOW`보다 `i`분 전에 게시됐다(최신순)."""
    return [
        {
            "title": f"기사 {i}",
            "originallink": f"https://news.example.com/{i}",
            "link": f"https://n.news.naver.com/{i}",
            "description": f"요약 {i}",
            "pubDate": format_datetime((NOW - dt.timedelta(minutes=i)).astimezone(KST)),
        }
        for i in range(count)
    ]


def _paged(rows: list[dict[str, str]]) -> Respond:
    """`start`와 `display`에 맞춰 잘라 주는 응답 함수."""

    def respond(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["start"])
        display = int(request.url.params["display"])
        return httpx.Response(200, json={"items": rows[start - 1 : start - 1 + display]})

    return respond


class FakeNaver:
    """가짜 네이버. `respond`가 응답을 주지 않으면 표본을 준다."""

    def __init__(self, respond: Respond | None = None) -> None:
        self.respond = respond
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET"
        assert str(request.url).startswith("https://naverapihub.apigw.ntruss.com/search/v1/news?")
        response = self.respond(request) if self.respond else None
        return response if response is not None else httpx.Response(200, json=_sample())

    def adapter(
        self, client_id: str | None = CLIENT_ID, client_secret: str | None = CLIENT_SECRET
    ) -> NaverAdapter:
        config = Config(
            _env_file=None,
            db_path="unused.db",
            naver_client_id=client_id,
            naver_client_secret=client_secret,
        )
        return NaverAdapter(config, transport=httpx.MockTransport(self), sleep=self.sleeps.append)

    def starts(self) -> list[str]:
        return [request.url.params["start"] for request in self.requests]


def _always(payload: Any, status: int = 200) -> Respond:
    return lambda _request: httpx.Response(status, json=payload)


def _edited(edit: Callable[[dict[str, Any]], None]) -> Respond:
    def respond(_request: httpx.Request) -> httpx.Response:
        payload = _sample()
        edit(payload)
        return httpx.Response(200, json=payload)

    return respond


def _call(server: FakeNaver, since: dt.datetime = LONG_AGO) -> contract.Call:
    adapter = server.adapter()
    return lambda: adapter.news("삼성전자", since)


# --- 계약 테스트 ---


def test_contract_normal_sends_two_key_headers() -> None:
    server = FakeNaver()
    contract.check_normal(_call(server), NewsItem, 6, BY_TIME)
    assert len(server.requests) == 1  # 100건 미만이라 한 쪽으로 끝난다
    request = server.requests[0]
    assert request.headers["X-NCP-APIGW-API-KEY-ID"] == CLIENT_ID
    assert request.headers["X-NCP-APIGW-API-KEY"] == CLIENT_SECRET
    assert dict(request.url.params) == {
        "query": "삼성전자",
        "display": "100",
        "start": "1",
        "sort": "date",
    }
    # 키는 주소에 넣지 않는다
    assert CLIENT_ID not in str(request.url) and CLIENT_SECRET not in str(request.url)


@pytest.mark.parametrize("field", ["title", "pubDate"])
def test_contract_missing_field(field: str) -> None:
    def drop(payload: dict[str, Any]) -> None:
        payload["items"][1].pop(field)

    error = contract.check_missing_field(_call(FakeNaver(_edited(drop))))
    assert field in error.cause and error.adapter == "naver" and error.operation == "news"
    assert error.raw_response


@pytest.mark.parametrize("status", [500, 503])
def test_contract_temporary(status: int) -> None:
    server = FakeNaver(lambda _request: httpx.Response(status, text="Server Error"))
    contract.check_temporary(_call(server), lambda: len(server.requests))
    assert [seconds for seconds in server.sleeps if seconds >= 1] == list(RETRY_DELAYS)


@pytest.mark.parametrize("status", [401, 403])
def test_contract_auth(status: int) -> None:
    server = FakeNaver(_always(GATEWAY_401, status))
    error = contract.check_auth(_call(server))
    assert error.cause == f"HTTP {status} 200 Authentication Failed"
    assert len(server.requests) == 1  # 재시도하지 않는다


def test_contract_empty() -> None:
    contract.check_empty(_call(FakeNaver(_always({"total": 0, "items": []}))))


def test_contract_paged() -> None:
    server = FakeNaver(_paged(_rows(130)))
    contract.check_paged(_call(server), NewsItem, 130, lambda: len(server.requests), BY_TIME)


# --- 변환 ---


def test_news_converts_sample_rows() -> None:
    items = FakeNaver().adapter().news("삼성전자", LONG_AGO)
    assert items[-1] == NewsItem(
        title="경북도, 대·중소기업 ‘AI 동반성장’으로 제조현장 혁신 본격화",
        url="https://tk.newdaily.co.kr/site/data/html/2026/12/30/2026123050413.html",
        publisher="tk.newdaily.co.kr",
        published_at=dt.datetime(2026, 12, 30, 12, 12, tzinfo=dt.UTC),  # 21:12 +0900
        snippet=(
            "시범사업 참여기업들은 지역 대학 출신 청년 5명을 신규 채용했으며 경일산업은 "
            "삼성전자 세탁기 부품을 수주하는 성과도 거뒀다. 본사업에 참여하는 두 앵커기업은 "
            "각각 물류관리와 생산설비 분야의 AI 전환을 맡는다...."
        ),
    )
    assert all(item.published_at.tzinfo is dt.UTC for item in items)
    by_host = {item.publisher: item for item in items}
    # 제목의 태그를 지운다
    assert by_host["tokenpost.kr"].title == "삼성전자 두고 엇갈린 외인·기관… 기관은 9,761억 원 샀다"
    assert "삼성SDI 1조821억" in by_host["newsclaim.co.kr"].title
    assert not any("<" in item.title or "<b>" in item.snippet for item in items)
    # 주소는 네이버 주소(`link`)가 아니라 원문 주소다. 도메인의 `www.`는 뗀다
    assert by_host["news.sbs.co.kr"].url.startswith("https://news.sbs.co.kr/news/endPage.do?")
    assert by_host["yonhapnewstv.co.kr"].url.startswith("http://www.yonhapnewstv.co.kr/")
    assert "econotelling.com" in by_host


def test_news_strips_tags_and_unescapes_references() -> None:
    def edit(payload: dict[str, Any]) -> None:
        row = payload["items"][0]
        row["title"] = (
            "  <b>삼성전자</b>,  &quot;AI&quot; &amp; 로봇\n&lt;단독&gt; R&#38;D&nbsp;확대 "
        )
        row["description"] = "<b>삼성</b>전자&apos;s   <B>HBM</B> &gt; 1위\t<br/>끝"

    item = FakeNaver(_edited(edit)).adapter().news("삼성전자", LONG_AGO)[-1]
    assert item.title == '삼성전자, "AI" & 로봇 <단독> R&D 확대'
    assert item.snippet == "삼성전자's HBM > 1위 끝"


@pytest.mark.parametrize("original", ["", "   ", None])
def test_news_uses_link_when_originallink_is_empty(original: str | None) -> None:
    def edit(payload: dict[str, Any]) -> None:
        payload["items"][2]["originallink"] = original

    items = FakeNaver(_edited(edit)).adapter().news("삼성전자", LONG_AGO)
    item = next(item for item in items if item.title.startswith("'만스피'"))
    assert item.url == "https://n.news.naver.com/mnews/article/055/0001414292?sid=101"
    assert item.publisher == "n.news.naver.com"


@pytest.mark.parametrize("link", ["", None, "주소 아님"])
def test_news_drops_item_without_usable_url(link: str | None) -> None:
    def edit(payload: dict[str, Any]) -> None:
        payload["items"][2]["originallink"] = ""
        payload["items"][2]["link"] = link

    items = FakeNaver(_edited(edit)).adapter().news("삼성전자", LONG_AGO)
    assert len(items) == 5 and not any(item.title.startswith("'만스피'") for item in items)


def test_news_without_description_has_empty_snippet() -> None:
    def edit(payload: dict[str, Any]) -> None:
        payload["items"][0].pop("description")

    assert FakeNaver(_edited(edit)).adapter().news("삼성전자", LONG_AGO)[-1].snippet == ""


def test_news_dedupes_by_url_and_sorts_ascending() -> None:
    def edit(payload: dict[str, Any]) -> None:
        rows = payload["items"]
        payload["items"] = [rows[3], *rows, rows[0]]

    items = FakeNaver(_edited(edit)).adapter().news("삼성전자", LONG_AGO)
    assert len(items) == 6
    assert [item.published_at for item in items] == sorted(item.published_at for item in items)


# --- 쪽 넘김과 기준 시각 ---


def test_news_stops_when_page_reaches_before_since() -> None:
    # 150분 전까지만 받는다. 둘째 쪽(100~199분 전)의 가장 오래된 기사가 기준보다 앞선다
    server = FakeNaver(_paged(_rows(450)))
    items = server.adapter().news("삼성전자", NOW - dt.timedelta(minutes=150))
    assert server.starts() == ["1", "101"]
    assert len(items) == 151
    assert items[0].title == "기사 150" and items[-1].title == "기사 0"


def test_news_stops_on_short_page() -> None:
    server = FakeNaver(_paged(_rows(230)))
    items = server.adapter().news("삼성전자", LONG_AGO)
    assert server.starts() == ["1", "101", "201"]
    assert len(items) == 230


def test_news_stops_after_ten_pages_and_marks_truncated(caplog: pytest.LogCaptureFixture) -> None:
    server = FakeNaver(_paged(_rows(1200)))
    adapter = server.adapter()
    assert adapter.truncated is False
    with caplog.at_level(logging.WARNING, logger="alpha_desk.adapters.naver"):
        items = adapter.news("삼성전자", LONG_AGO)
    # `start`는 API 한계(1000) 안쪽인 901까지다
    assert server.starts() == [str(page * 100 + 1) for page in range(10)]
    assert len(items) == 1000
    # 쪽 사이에 호출 간격(0.2초)을 지킨다
    assert len(server.sleeps) == 9 and all(0 < seconds <= 0.2 for seconds in server.sleeps)
    # 기준 시각까지 닿지 못하고 멈춘 것을 알린다
    assert adapter.truncated is True
    assert "10쪽에서 멈췄습니다" in caplog.text

    # 다음 호출이 기준 시각에 닿으면 표시를 내린다
    adapter.news("삼성전자", NOW - dt.timedelta(minutes=150))
    assert adapter.truncated is False


def test_news_reaching_since_on_last_page_is_not_truncated() -> None:
    server = FakeNaver(_paged(_rows(1200)))
    adapter = server.adapter()
    # 열째 쪽(900~999분 전)의 가장 오래된 기사가 기준보다 앞선다
    items = adapter.news("삼성전자", NOW - dt.timedelta(minutes=950))
    assert len(server.requests) == 10 and len(items) == 951
    assert adapter.truncated is False


def test_news_since_boundary_is_inclusive() -> None:
    server = FakeNaver(_paged(_rows(10)))
    at_five = NOW - dt.timedelta(minutes=5)
    assert len(server.adapter().news("삼성전자", at_five)) == 6  # 같은 시각의 기사는 받는다
    later = at_five + dt.timedelta(seconds=1)
    assert len(server.adapter().news("삼성전자", later)) == 5
    # 다른 시간대의 같은 순간도 똑같이 견준다
    assert len(server.adapter().news("삼성전자", at_five.astimezone(KST))) == 6


def test_news_requires_aware_since() -> None:
    server = FakeNaver()
    with pytest.raises(ValueError, match="시간대"):
        server.adapter().news("삼성전자", dt.datetime(2026, 12, 30, 12, 0))
    assert server.requests == []


# --- 오류 구분 ---


def test_rate_limit_raises_temporary_without_retry() -> None:
    server = FakeNaver(_always({"error": {"errorCode": "429", "message": "Quota Exceeded"}}, 429))
    with pytest.raises(TemporaryError, match="하루 호출 한도") as info:
        server.adapter().news("삼성전자", LONG_AGO)
    assert len(server.requests) == 1  # 하루 한도는 다시 불러도 풀리지 않는다
    assert "Quota Exceeded" in (info.value.raw_response or "")


@pytest.mark.parametrize("code", ["SE01", "SE02", "SE03", "SE04", "SE05", "SE06"])
def test_search_error_is_format_changed(code: str) -> None:
    server = FakeNaver(_always(SEARCH_ERROR | {"errorCode": code}, 400))
    error = contract.check_missing_field(_call(server))
    assert error.cause == f"HTTP 400 {code} Invalid display value"
    assert len(server.requests) == 1


def test_system_error_is_retried_then_temporary() -> None:
    # SE99가 5xx가 아닌 상태 코드로 와도 일시 오류로 다룬다
    server = FakeNaver(_always({"errorCode": "SE99", "errorMessage": "System Error"}, 400))
    error = contract.check_temporary(_call(server), lambda: len(server.requests))
    assert "System Error" in (error.raw_response or "")


def test_server_error_recovers_on_retry() -> None:
    def respond(_request: httpx.Request) -> httpx.Response | None:
        return httpx.Response(500, text="oops") if len(server.requests) == 1 else None

    server = FakeNaver(respond)
    assert len(server.adapter().news("삼성전자", LONG_AGO)) == 6
    assert len(server.requests) == 2


def test_other_status_is_format_changed() -> None:
    server = FakeNaver(lambda _request: httpx.Response(404, text="<html>Not Found</html>"))
    error = contract.check_missing_field(_call(server))
    assert error.cause == "HTTP 404"


@pytest.mark.parametrize("body", ["<html>오류</html>", "[]"])
def test_non_object_response_is_format_changed(body: str) -> None:
    server = FakeNaver(lambda _request: httpx.Response(200, text=body))
    assert "JSON 객체" in contract.check_missing_field(_call(server)).cause


@pytest.mark.parametrize("items", [None, {"title": "x"}, "없음"])
def test_missing_items_is_format_changed(items: Any) -> None:
    def edit(payload: dict[str, Any]) -> None:
        if items is None:
            payload.pop("items")
        else:
            payload["items"] = items

    assert "items" in contract.check_missing_field(_call(FakeNaver(_edited(edit)))).cause


def test_non_object_row_is_format_changed() -> None:
    def edit(payload: dict[str, Any]) -> None:
        payload["items"][0] = "기사"

    contract.check_missing_field(_call(FakeNaver(_edited(edit))))


@pytest.mark.parametrize("value", ["2026-12-30 21:12", "", "Wed, 30 Dec 2026 21:12:00 -0000"])
def test_bad_pub_date_is_format_changed(value: str) -> None:
    def edit(payload: dict[str, Any]) -> None:
        payload["items"][0]["pubDate"] = value

    assert "pubDate" in contract.check_missing_field(_call(FakeNaver(_edited(edit)))).cause


# --- 키 ---


@pytest.mark.parametrize(
    ("client_id", "client_secret"), [(None, None), (CLIENT_ID, None), (None, CLIENT_SECRET)]
)
def test_missing_key_is_unavailable_and_raises_auth_without_calling(
    client_id: str | None, client_secret: str | None
) -> None:
    server = FakeNaver()
    adapter = server.adapter(client_id, client_secret)
    assert adapter.available() is False
    with pytest.raises(AuthError, match="설정되지 않았습니다"):
        adapter.news("삼성전자", LONG_AGO)
    with pytest.raises(AuthError):
        adapter.check()
    assert server.requests == []


def test_available_with_both_keys() -> None:
    adapter = FakeNaver().adapter()
    assert adapter.available() is True and adapter.name == "naver"


@pytest.mark.parametrize("status", [401, 400, 429, 200])
def test_keys_are_masked_in_errors_and_logs(status: int, caplog: pytest.LogCaptureFixture) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if len(server.requests) <= 1:
            # httpx의 오류 문구에 키가 섞이는 경우
            raise httpx.ConnectError(f"{CLIENT_ID} {CLIENT_SECRET} 연결 실패", request=request)
        # 받은 키를 되돌려 주는 오류 본문
        echoed = f"key {CLIENT_SECRET} of {CLIENT_ID}"
        payload = {"error": {"errorCode": "200", "message": echoed}, "echo": echoed}
        return httpx.Response(status, json=payload)

    server = FakeNaver(respond)
    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises((AuthError, TemporaryError, FormatChangedError)) as info,
    ):
        server.adapter().news("삼성전자", LONG_AGO)
    error = info.value
    for text in (str(error), error.cause, error.raw_response or "", caplog.text):
        assert CLIENT_ID not in text and CLIENT_SECRET not in text
    assert MASK in (error.raw_response or "")
    assert "연결 실패" in caplog.text and MASK in caplog.text


def test_keys_are_masked_after_retries() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"{CLIENT_SECRET} 연결 실패", request=request)

    with pytest.raises(TemporaryError) as info:
        FakeNaver(respond).adapter().news("삼성전자", LONG_AGO)
    assert CLIENT_SECRET not in str(info.value) and MASK in info.value.cause


def test_fixtures_have_no_request_headers() -> None:
    for path in FIXTURES.iterdir():
        text = path.read_text(encoding="utf-8").upper()
        assert "X-NCP-APIGW" not in text and "APIGW.NTRUSS.COM" not in text


# --- 점검 ---


def test_check_searches_one_item() -> None:
    server = FakeNaver()
    server.adapter().check()
    assert len(server.requests) == 1
    assert dict(server.requests[0].url.params) == {
        "query": "삼성전자",
        "display": "1",
        "start": "1",
        "sort": "date",
    }


def test_check_without_items_is_format_changed() -> None:
    with pytest.raises(FormatChangedError, match="검색 결과가 없습니다") as info:
        FakeNaver(_always({"items": []})).adapter().check()
    assert info.value.operation == "check"


def test_check_raises_on_auth_and_format() -> None:
    with pytest.raises(AuthError):
        FakeNaver(_always(GATEWAY_401, 401)).adapter().check()
    broken = _sample()
    broken["items"][0].pop("pubDate")
    with pytest.raises(FormatChangedError, match="pubDate"):
        FakeNaver(_always(broken)).adapter().check()
