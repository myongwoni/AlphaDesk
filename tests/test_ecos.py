import datetime as dt
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from alpha_desk.adapters.ecos import EcosAdapter
from alpha_desk.adapters.http import MASK, RETRY_DELAYS
from alpha_desk.config import Config
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    FormatChangedError,
    MacroPoint,
    NotSupportedError,
    TemporaryError,
)
from tests import adapter_contract as contract

FIXTURES = Path(__file__).parent / "fixtures" / "ecos"
API_KEY = "ECOSKEY-FOR-TEST"
NOW = dt.datetime(2026, 12, 26, 16, 0, tzinfo=dt.UTC)  # 한국시간 12-27 01:00
START, END = dt.date(2026, 12, 18), dt.date(2026, 12, 24)
BASE_RATE = "722Y001/D/0101000"
BASE_RATE_MONTHLY = "722Y001/M/0101000"
BOND_3Y = "817Y002/D/010200000"
USD_KRW = "731Y001/D/0000001"

Respond = Callable[[httpx.Request], httpx.Response | None]


def _sample(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _result(code: str, message: str = "오류") -> dict[str, Any]:
    """표본이 없는 오류 응답. 코드만 제공자 문서를 따르고 설명은 지어낸 것이다."""
    return {"RESULT": {"CODE": code, "MESSAGE": message}}


def _segments(request: httpx.Request) -> list[str]:
    """주소의 경로를 나눈 것. 서비스, 키, 형식, 언어, 시작행, 끝행, 통계표, 주기, 시작, 끝, 항목"""
    return request.url.path.removeprefix("/api/").split("/")


class FakeEcos:
    """가짜 ECOS. `respond`가 응답을 주지 않으면 표본을, 표본도 없으면 `INFO-200`을 준다."""

    def __init__(self, respond: Respond | None = None) -> None:
        self.respond = respond
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.now = NOW

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET" and request.url.host == "ecos.bok.or.kr"
        response = self.respond(request) if self.respond else None
        if response is not None:
            return response
        segments = _segments(request)
        path = FIXTURES / f"{segments[6]}_{segments[7]}.json"
        if not path.exists():
            return httpx.Response(200, json=_sample("error_INFO-200"))
        return httpx.Response(200, content=path.read_bytes())

    def adapter(self, api_key: str | None = API_KEY) -> EcosAdapter:
        config = Config(_env_file=None, db_path="unused.db", ecos_api_key=api_key)
        return EcosAdapter(
            config,
            transport=httpx.MockTransport(self),
            sleep=self.sleeps.append,
            now=lambda: self.now,
        )


def _always(payload: Any, status: int = 200) -> Respond:
    return lambda _request: httpx.Response(status, json=payload)


def _edited(edit: Callable[[dict[str, Any]], None], name: str = "722Y001_D") -> Respond:
    """표본을 고쳐서 주는 응답 함수."""

    def respond(_request: httpx.Request) -> httpx.Response:
        payload = _sample(name)
        edit(payload)
        return httpx.Response(200, json=payload)

    return respond


def _call(server: FakeEcos, code: str = BASE_RATE) -> list[MacroPoint]:
    return server.adapter().macro_points(code, START, END)


# --- 계약 테스트(어댑터 명세 7절). 한 번에 다 받으므로 나눠 오는 응답은 없다 ---


def test_contract_normal() -> None:
    server = FakeEcos()
    points = contract.check_normal(lambda: _call(server), MacroPoint, 7)
    assert points[0] == MacroPoint(date=dt.date(2026, 12, 18), value=3.25)
    assert points[-1] == MacroPoint(date=dt.date(2026, 12, 24), value=3.25)
    assert len(server.requests) == 1


def test_contract_missing_field() -> None:
    def edit(payload: dict[str, Any]) -> None:
        del payload["StatisticSearch"]["row"][2]["TIME"]

    error = contract.check_missing_field(lambda: _call(FakeEcos(_edited(edit))))
    assert "TIME" in error.cause


@pytest.mark.parametrize("code", ["ERROR-400", "ERROR-500", "ERROR-600", "ERROR-601", "ERROR-602"])
def test_contract_temporary(code: str) -> None:
    server = FakeEcos(_always(_result(code)))
    error = contract.check_temporary(lambda: _call(server), lambda: len(server.requests))
    assert code in (error.raw_response or "")
    # 호출 간격을 지키느라 쉰 것을 빼면 재시도 사이에 쉰 시간만 남는다
    assert [seconds for seconds in server.sleeps if seconds >= 1] == list(RETRY_DELAYS)


@pytest.mark.parametrize("status", [429, 500, 503])
def test_contract_temporary_http_status(status: int) -> None:
    server = FakeEcos(_always({}, status))
    contract.check_temporary(lambda: _call(server), lambda: len(server.requests))


def test_contract_auth() -> None:
    server = FakeEcos(_always(_sample("error_INFO-100")))
    error = contract.check_auth(lambda: _call(server))
    assert "INFO-100" in error.cause
    assert len(server.requests) == 1  # 다시 부르지 않는다


def test_contract_empty() -> None:
    server = FakeEcos(_always(_sample("error_INFO-200")))
    contract.check_empty(lambda: _call(server))
    assert len(server.requests) == 1


# --- 값과 날짜 ---


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (BASE_RATE, [(18, 3.25), (19, 3.25), (20, 3.25), (21, 3.25), (22, 3.25), (23, 3.25)]),
        (BOND_3Y, [(18, 3.543), (21, 3.528), (22, 3.475), (23, 3.463), (24, 3.456)]),
        (USD_KRW, [(18, 1349.9), (21, 1340.9), (22, 1337.2), (23, 1337.6), (24, 1338.2)]),
    ],
)
def test_macro_points_converts_daily_rows(code: str, expected: list[tuple[int, float]]) -> None:
    points = _call(FakeEcos(), code)
    wanted = [MacroPoint(date=dt.date(2026, 12, day), value=value) for day, value in expected]
    assert points[: len(wanted)] == wanted
    assert all(type(point.value) is float for point in points)


def test_macro_points_monthly_uses_first_day_of_month() -> None:
    server = FakeEcos()
    points = server.adapter().macro_points(
        BASE_RATE_MONTHLY, dt.date(2026, 6, 15), dt.date(2026, 11, 20)
    )
    assert points == [
        MacroPoint(date=dt.date(2026, 6, 1), value=2.5),
        MacroPoint(date=dt.date(2026, 7, 1), value=2.75),
        MacroPoint(date=dt.date(2026, 8, 1), value=3.0),
        MacroPoint(date=dt.date(2026, 9, 1), value=3.0),
        MacroPoint(date=dt.date(2026, 10, 1), value=3.0),
        MacroPoint(date=dt.date(2026, 11, 1), value=3.25),
    ]
    assert _segments(server.requests[0])[7:] == ["M", "202606", "202611", "0101000"]


def test_macro_points_daily_rows_out_of_range_are_dropped() -> None:
    # 표본은 12-18부터 12-24까지다. 12-20~12-22만 요청하면 그 밖의 행은 버린다
    points = (
        FakeEcos().adapter().macro_points(BASE_RATE, dt.date(2026, 12, 20), dt.date(2026, 12, 22))
    )
    assert [point.date.day for point in points] == [20, 21, 22]


def test_macro_points_builds_address_from_code_and_dates() -> None:
    server = FakeEcos()
    server.adapter().macro_points(f" {BOND_3Y} ", START, END)
    assert _segments(server.requests[0]) == [
        "StatisticSearch",
        API_KEY,
        "json",
        "kr",
        "1",
        "100000",
        "817Y002",
        "D",
        "20261218",
        "20261224",
        "010200000",
    ]
    assert server.requests[0].url.query == b""  # 인자는 모두 경로로 간다


def test_macro_points_skips_blank_and_non_numeric_values() -> None:
    def edit(payload: dict[str, Any]) -> None:
        rows = payload["StatisticSearch"]["row"]
        rows[0]["DATA_VALUE"] = ""
        rows[1]["DATA_VALUE"] = None
        rows[2]["DATA_VALUE"] = "-"
        rows[3]["DATA_VALUE"] = "NaN"
        rows[4]["DATA_VALUE"] = "1,349.9"
        del rows[5]["DATA_VALUE"]

    points = _call(FakeEcos(_edited(edit)))
    assert points == [
        MacroPoint(date=dt.date(2026, 12, 22), value=1349.9),
        MacroPoint(date=dt.date(2026, 12, 24), value=3.25),
    ]


def test_macro_points_sorts_and_dedupes_rows() -> None:
    def edit(payload: dict[str, Any]) -> None:
        rows = payload["StatisticSearch"]["row"]
        rows.reverse()
        rows.append(dict(rows[0]))
        payload["StatisticSearch"]["list_total_count"] = len(rows)

    contract.check_normal(lambda: _call(FakeEcos(_edited(edit))), MacroPoint, 7)


def test_macro_points_start_after_end_returns_empty_without_calling() -> None:
    server = FakeEcos()
    assert server.adapter().macro_points(BASE_RATE, END, START) == []
    assert server.requests == []


@pytest.mark.parametrize(
    "code",
    ["", "722Y001", "722Y001/D", "722Y001/D/0101000/extra", "722Y001//0101000", "722 Y001/D/1"],
)
def test_macro_points_rejects_malformed_code(code: str) -> None:
    server = FakeEcos()
    with pytest.raises(NotSupportedError) as info:
        _call(server, code)
    assert "통계표/주기/항목" in info.value.cause
    assert server.requests == []


@pytest.mark.parametrize("cycle", ["Q", "A", "d", "DD"])
def test_macro_points_rejects_unsupported_cycle(cycle: str) -> None:
    server = FakeEcos()
    with pytest.raises(NotSupportedError) as info:
        _call(server, f"722Y001/{cycle}/0101000")
    assert "주기" in info.value.cause
    assert server.requests == []


# --- 오류 판정 ---


@pytest.mark.parametrize("name", ["error_ERROR-101", "error_ERROR-301"])
def test_other_error_code_is_format_changed(name: str) -> None:
    server = FakeEcos(_always(_sample(name)))
    with pytest.raises(FormatChangedError) as info:
        _call(server)
    assert name.removeprefix("error_") in info.value.cause
    assert len(server.requests) == 1


@pytest.mark.parametrize("payload", [{}, {"unexpected": 1}, [], "text"])
def test_response_without_service_and_result_is_format_changed(payload: Any) -> None:
    with pytest.raises(FormatChangedError) as info:
        _call(FakeEcos(_always(payload)))
    assert "StatisticSearch도 RESULT도 없습니다" in info.value.cause


def test_non_json_response_is_format_changed() -> None:
    server = FakeEcos(lambda _request: httpx.Response(200, text="<html>점검 중</html>"))
    with pytest.raises(FormatChangedError) as info:
        _call(server)
    assert "점검 중" in (info.value.raw_response or "")


@pytest.mark.parametrize("status", [401, 403])
def test_http_auth_status_without_result_is_auth(status: int) -> None:
    with pytest.raises(AuthError):
        _call(FakeEcos(_always({}, status)))


@pytest.mark.parametrize("body", [{}, {"row": None}, {"row": {}}, []])
def test_missing_row_list_is_format_changed(body: Any) -> None:
    with pytest.raises(FormatChangedError) as info:
        _call(FakeEcos(_always({"StatisticSearch": body})))
    assert "row" in info.value.cause


def test_bad_time_is_format_changed() -> None:
    def edit(payload: dict[str, Any]) -> None:
        payload["StatisticSearch"]["row"][0]["TIME"] = "202612"  # 일별 요청에 월별 형식

    with pytest.raises(FormatChangedError) as info:
        _call(FakeEcos(_edited(edit)))
    assert "TIME" in info.value.cause


def test_row_that_is_not_object_is_format_changed() -> None:
    def edit(payload: dict[str, Any]) -> None:
        payload["StatisticSearch"]["row"][0] = "20261218"

    with pytest.raises(FormatChangedError):
        _call(FakeEcos(_edited(edit)))


@pytest.mark.parametrize("field", ["STAT_CODE", "ITEM_CODE1"])
def test_row_of_other_item_is_format_changed(field: str) -> None:
    def edit(payload: dict[str, Any]) -> None:
        payload["StatisticSearch"]["row"][3][field] = "OTHER"

    with pytest.raises(FormatChangedError) as info:
        _call(FakeEcos(_edited(edit)))
    assert "다른 항목" in info.value.cause


def test_truncated_rows_are_format_changed() -> None:
    def edit(payload: dict[str, Any]) -> None:
        payload["StatisticSearch"]["list_total_count"] = 100_001

    with pytest.raises(FormatChangedError) as info:
        _call(FakeEcos(_edited(edit)))
    assert "100001" in info.value.cause


# --- 설정 ---


@pytest.mark.parametrize("api_key", [None, ""])
def test_missing_key_raises_auth_without_calling(api_key: str | None) -> None:
    server = FakeEcos()
    adapter = server.adapter(api_key=api_key)
    assert adapter.available() is False
    with pytest.raises(AuthError) as info:
        adapter.macro_points(BASE_RATE, START, END)
    assert "설정되지 않았습니다" in info.value.cause
    with pytest.raises(AuthError):
        adapter.check()
    assert server.requests == []


def test_available_with_key() -> None:
    adapter = FakeEcos().adapter()
    assert adapter.available() is True
    assert adapter.name == "ecos"


# --- 비밀값. 인증키가 주소의 경로에 들어간다 ---


def test_api_key_is_masked_in_errors_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if len(server.requests) <= 1:
            # httpx의 오류 문구에 주소가 섞이는 경우
            raise httpx.ConnectError(f"{request.url} 연결 실패", request=request)
        return httpx.Response(200, json=_result("ERROR-100", f"잘못된 요청: {request.url}"))

    server = FakeEcos(respond)
    with caplog.at_level(logging.DEBUG), pytest.raises(FormatChangedError) as info:
        _call(server)
    error = info.value
    assert API_KEY in str(server.requests[0].url)  # 인증키는 주소로 간다
    for text in (str(error), error.cause, error.raw_response or "", caplog.text):
        assert API_KEY not in text
    assert MASK in error.cause and MASK in (error.raw_response or "")
    # 재시도 로그에는 원인이 남되 주소의 인증키는 가려진다
    assert "연결 실패" in caplog.text and MASK in caplog.text


def test_api_key_is_masked_after_retries() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"{request.url} 연결 실패", request=request)

    with pytest.raises(TemporaryError) as info:
        _call(FakeEcos(respond))
    assert API_KEY not in str(info.value) and MASK in info.value.cause


def test_address_is_not_logged_on_success(caplog: pytest.LogCaptureFixture) -> None:
    server = FakeEcos()
    with caplog.at_level(logging.DEBUG):
        assert len(_call(server)) == 7
    assert API_KEY not in caplog.text and "ecos.bok.or.kr" not in caplog.text


def test_api_key_with_special_characters_is_masked_in_every_encoding() -> None:
    api_key = "KEY with+odd/chars&=%~*"

    def respond(request: httpx.Request) -> httpx.Response:
        sent = request.url.raw_path.decode()  # httpx가 실제로 보낸 모양
        echoed = f"{sent} | {quote(api_key, safe='')} | {api_key}"
        return httpx.Response(200, json=_result("ERROR-100", echoed))

    server = FakeEcos(respond)
    with pytest.raises(FormatChangedError) as info:
        server.adapter(api_key=api_key).macro_points(BASE_RATE, START, END)
    error = info.value
    raw_path = server.requests[0].url.raw_path.decode()
    # 키 안의 `/`가 경로를 나누지 않는다
    assert raw_path.endswith("/json/kr/1/100000/722Y001/D/20261218/20261224/0101000")
    assert raw_path.count("/") == 12
    for text in (str(error), error.cause, error.raw_response or ""):
        for part in ("KEY", "odd", "chars"):
            assert part not in text
    assert error.cause.count(MASK) == 3


# --- 점검 ---


def test_check_requests_base_rate_for_last_thirty_days_in_kst() -> None:
    server = FakeEcos()
    server.adapter().check()
    assert len(server.requests) == 1
    # 한국 날짜는 12-27이다(UTC로는 12-26)
    assert _segments(server.requests[0])[6:] == ["722Y001", "D", "20261127", "20261227", "0101000"]


@pytest.mark.parametrize(
    ("payload", "error_type"),
    [
        ("error_INFO-100", AuthError),
        ("error_INFO-200", FormatChangedError),  # 기준금리는 달력일마다 행이 있다
        ("error_ERROR-101", FormatChangedError),
    ],
)
def test_check_raises_on_auth_empty_and_format(
    payload: str, error_type: type[AdapterError]
) -> None:
    with pytest.raises(error_type) as info:
        FakeEcos(_always(_sample(payload))).adapter().check()
    assert info.value.operation == "check"


def test_check_raises_temporary_after_retries() -> None:
    server = FakeEcos(_always({}, 503))
    with pytest.raises(TemporaryError):
        server.adapter().check()
    assert len(server.requests) == 1 + len(RETRY_DELAYS)
