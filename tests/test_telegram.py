import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from alpha_desk.adapters.notify import render, units
from alpha_desk.adapters.telegram import LIMIT, MARKUP, MIN_INTERVAL, TelegramAdapter
from alpha_desk.config import Config
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    FormatChangedError,
    Message,
    MessageSection,
    TemporaryError,
)
from tests import adapter_contract as contract

# 응답 표본은 문서 기준이다. 실제 응답이 아니라 공식 문서(Bot API)의 모양대로 손으로 만들었다.
# `error_400_chat_not_found`만 실제 응답 기준이다(틀린 채팅 ID로 보냈을 때 받은 본문)
FIXTURES = Path(__file__).parent / "fixtures" / "telegram"
TOKEN = "000000:TEST_TOKEN"  # 진짜 토큰처럼 `숫자:글자` 모양이지만 가짜 값이다
CHAT_ID = "-1009999999999"
SEND_PATH = f"/bot{TOKEN}/sendMessage"
RETRY_AFTER = 3.0  # 표본 `error_429`가 알려 주는 시간. 호출 간격(1초 이하)과 구분된다

Respond = Callable[[httpx.Request], httpx.Response]


def _sample(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _always(payload: Any, status: int = 200) -> Respond:
    return lambda _request: httpx.Response(status, json=payload)


def _error(code: int) -> Respond:
    """텔레그램은 `error_code`와 같은 HTTP 상태를 준다."""
    return _always(_sample(f"error_{code}"), code)


class FakeTelegram:
    """가짜 텔레그램. `respond`가 없으면 주소에 맞는 성공 표본을 준다."""

    def __init__(self, respond: Respond | None = None) -> None:
        self.respond = respond
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "api.telegram.org"
        if self.respond:
            return self.respond(request)
        name = "get_me" if request.url.path.endswith("/getMe") else "send_message_ok"
        return httpx.Response(200, content=(FIXTURES / f"{name}.json").read_bytes())

    def adapter(self, token: str | None = TOKEN, chat_id: str | None = CHAT_ID) -> TelegramAdapter:
        config = Config(
            _env_file=None, db_path="unused.db", telegram_bot_token=token, telegram_chat_id=chat_id
        )
        return TelegramAdapter(
            config, transport=httpx.MockTransport(self), sleep=self.sleeps.append
        )

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]

    def texts(self) -> list[str]:
        return [body["text"] for body in self.bodies()]


def _text(*lines: str, heading: str | None = None) -> MessageSection:
    return MessageSection(heading=heading, lines=lines, is_table=False)


def _table(*lines: str, heading: str | None = None) -> MessageSection:
    return MessageSection(heading=heading, lines=lines, is_table=True)


SHORT = Message(title="🧪 시험", sections=(_text("한 줄"),))
# 구역 셋이 저마다 기준의 절반을 넘어 조각 셋으로 나뉜다
LONG = Message(
    title="긴 메시지",
    sections=tuple(_text(f"{index}번 " + "가" * 2500) for index in (1, 2, 3)),
    url="https://example.com/a",
)


def _send(server: FakeTelegram, message: Message = SHORT) -> list[Any]:
    server.adapter().send(message)
    return []


# --- 요청 ---


def test_send_posts_send_message_body() -> None:
    server = FakeTelegram()
    server.adapter().send(SHORT)
    (request,) = server.requests
    assert request.method == "POST" and request.url.path == SEND_PATH
    assert not request.url.query
    assert server.bodies() == [
        {
            "chat_id": CHAT_ID,
            "text": "<b>🧪 시험</b>\n한 줄",
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
    ]


def test_send_escapes_special_characters() -> None:
    message = Message(
        title="A&B <공시>",
        sections=(
            _text("1 < 2 && 3 > 2", "&amp;는 그대로"),
            _table("+7.25%  <b>종목</b>", heading="(P&L)"),
        ),
        url="https://example.com/view?a=1&b=<2>",
    )
    server = FakeTelegram()
    server.adapter().send(message)
    assert server.texts() == [
        "<b>A&amp;B &lt;공시&gt;</b>\n"
        "1 &lt; 2 &amp;&amp; 3 &gt; 2\n"
        "&amp;amp;는 그대로\n"
        "\n"
        "(P&amp;L)\n"
        "<pre>+7.25%  &lt;b&gt;종목&lt;/b&gt;</pre>\n"
        "https://example.com/view?a=1&amp;b=&lt;2&gt;"
    ]


def test_send_splits_long_message_in_order() -> None:
    server = FakeTelegram()
    server.adapter().send(LONG)
    texts = server.texts()
    assert texts == render(LONG, MARKUP) and len(texts) == 3
    assert [text.split("\n")[0] for text in texts] == [
        f"<b>긴 메시지 ({index}/3)</b>" for index in (1, 2, 3)
    ]
    assert ["1번" in texts[0], "2번" in texts[1], "3번" in texts[2]] == [True] * 3
    assert texts[-1].endswith("\nhttps://example.com/a")
    assert all(units(text) <= LIMIT for text in texts)
    assert {request.url.path for request in server.requests} == {SEND_PATH}


def test_send_keeps_min_interval_between_chunks() -> None:
    server = FakeTelegram()
    server.adapter().send(LONG)
    # 가짜 시계가 없어 조각 사이에서 간격 이하로 쉬는지만 본다
    assert len(server.sleeps) == 2 and all(0 < wait <= MIN_INTERVAL for wait in server.sleeps)


# --- 오류 구분 ---


@pytest.mark.parametrize("code", [401, 403, 404])
def test_send_auth_error_codes(code: int) -> None:
    server = FakeTelegram(_error(code))
    error = contract.check_auth(lambda: _send(server))
    description = _sample(f"error_{code}")["description"]
    assert error.cause == f"{code}: {description}"
    assert error.adapter == "telegram" and error.operation == "send"
    assert description in (error.raw_response or "")
    assert len(server.requests) == 1  # 다시 부르지 않는다


def test_send_other_error_code_is_format_changed_with_description() -> None:
    server = FakeTelegram(_error(400))
    error = contract.check_missing_field(lambda: _send(server))
    assert error.cause == "400: Bad Request: message text is empty"
    assert len(server.requests) == 1


def test_send_wrong_chat_id_is_auth_error() -> None:
    # 실제 응답 기준 표본이다. 400이지만 설정 오류라 형식 변경으로 보지 않는다
    server = FakeTelegram(_always(_sample("error_400_chat_not_found"), 400))
    error = contract.check_auth(lambda: _send(server))
    assert error.cause == "400: Bad Request: chat not found"
    assert error.adapter == "telegram" and error.operation == "send"
    assert len(server.requests) == 1


def test_send_judges_by_body_not_http_status() -> None:
    # HTTP 200이어도 본문이 `ok=false`면 실패다
    with pytest.raises(AuthError):
        _send(FakeTelegram(_always(_sample("error_401"), 200)))
    # `error_code`가 없으면 HTTP 상태로 구분한다
    with pytest.raises(AuthError) as info:
        _send(FakeTelegram(_always({"ok": False, "description": "Forbidden"}, 403)))
    assert info.value.cause == "403: Forbidden"


def test_send_body_only_rate_limit_is_temporary_without_resend() -> None:
    server = FakeTelegram(_always(_sample("error_429"), 200))
    with pytest.raises(TemporaryError) as info:
        _send(server)
    assert info.value.cause.startswith("429: Too Many Requests")
    assert len(server.requests) == 1 and RETRY_AFTER not in server.sleeps


@pytest.mark.parametrize(
    "respond",
    [
        lambda _request: httpx.Response(200, text="<html>점검 중</html>"),
        lambda _request: httpx.Response(400, text="Bad Request"),
        _always({"result": {"message_id": 1}}),  # `ok`가 없다
        _always(_sample("send_message_ok"), 400),  # HTTP 상태가 오류면 `ok: true`를 믿지 않는다
        _always({"ok": "true"}),  # `ok`가 참·거짓이 아니다
        _always([{"ok": True}]),
        _always({"ok": False}, 400),  # `description`이 없다
    ],
)
def test_send_unexpected_body_is_format_changed(respond: Respond) -> None:
    server = FakeTelegram(respond)
    with pytest.raises(FormatChangedError) as info:
        _send(server)
    assert info.value.raw_response is not None
    assert len(server.requests) == 1


@pytest.mark.parametrize("status", [401, 403, 404])
@pytest.mark.parametrize(
    "body",
    [
        {"text": "Not Found"},  # JSON이 아니다
        {"json": {"result": {}}},  # `ok`가 없다
        {"json": {"ok": True, "result": {"message_id": 1}}},  # 상태와 본문이 어긋난다
        {"json": {"ok": False, "error_code": 400, "description": "Bad Request"}},
    ],
)
def test_send_http_auth_status_is_auth_error_whatever_body(
    status: int, body: dict[str, Any]
) -> None:
    server = FakeTelegram(lambda _request: httpx.Response(status, **body))
    error = contract.check_auth(lambda: _send(server))
    assert str(status) in error.cause
    assert len(server.requests) == 1


def test_send_server_error_retries_then_temporary() -> None:
    server = FakeTelegram(_always({"ok": False, "error_code": 502}, 502))
    error = contract.check_temporary(lambda: _send(server), lambda: len(server.requests))
    assert "HTTP 502" in error.cause


# --- 한도 초과 ---


def test_send_rate_limited_waits_then_resends_same_chunk() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        if len(server.requests) == 2:  # 둘째 조각의 첫 시도
            return httpx.Response(429, json=_sample("error_429"))
        return httpx.Response(200, json=_sample("send_message_ok"))

    server = FakeTelegram(respond)
    server.adapter().send(LONG)
    chunks = render(LONG, MARKUP)
    assert server.texts() == [chunks[0], chunks[1], chunks[1], chunks[2]]
    assert server.sleeps.count(RETRY_AFTER) == 1


def test_send_rate_limited_gives_up_after_two_resends() -> None:
    server = FakeTelegram(_error(429))
    with pytest.raises(TemporaryError) as info:
        _send(server, LONG)
    assert "429" in info.value.cause and "조각 1/3" in info.value.cause
    assert len(server.requests) == 3 and server.sleeps.count(RETRY_AFTER) == 2
    assert len(set(server.texts())) == 1  # 남은 조각은 보내지 않는다


def test_send_rate_limited_does_not_wait_over_limit() -> None:
    payload = _sample("error_429")
    payload["parameters"]["retry_after"] = 31
    server = FakeTelegram(_always(payload, 429))
    with pytest.raises(TemporaryError):
        _send(server)
    assert len(server.requests) == 1 and server.sleeps == []


@pytest.mark.parametrize(
    "limited",
    [
        httpx.Response(429, text="Too Many Requests", headers={"Retry-After": "7"}),
        httpx.Response(429, json={"ok": False, "error_code": 429}, headers={"Retry-After": "7"}),
        # 상태가 429면 본문이 `ok: true`여도 성공으로 보지 않는다
        httpx.Response(429, json={"ok": True, "result": {}}, headers={"Retry-After": "7"}),
    ],
)
def test_send_rate_limited_reads_retry_after_header_when_body_has_none(
    limited: httpx.Response,
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        if len(server.requests) == 1:
            return limited
        return httpx.Response(200, json=_sample("send_message_ok"))

    server = FakeTelegram(respond)
    _send(server)
    assert len(server.requests) == 2 and server.sleeps.count(7.0) == 1


@pytest.mark.parametrize(
    "respond",
    [
        _always({"ok": False, "error_code": 429, "description": "Too Many Requests"}, 429),
        _always({"ok": False, "error_code": 429, "parameters": {"retry_after": "3"}}, 429),
        _always({"ok": False, "error_code": 429, "parameters": {"retry_after": True}}, 429),
        lambda _request: httpx.Response(429, text="Too Many Requests"),
    ],
)
def test_send_rate_limited_without_usable_retry_after_still_resends(respond: Respond) -> None:
    server = FakeTelegram(respond)
    with pytest.raises(TemporaryError):
        _send(server)
    # 알려 준 시간이 없으면 기본 시간(1초)만큼 기다린 뒤 다시 보낸다
    assert len(server.requests) == 3 and server.sleeps.count(1.0) >= 2


# --- 조각 실패 ---


def test_send_stops_at_failed_chunk() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        if len(server.requests) == 2:
            return httpx.Response(400, json=_sample("error_400"))
        return httpx.Response(200, json=_sample("send_message_ok"))

    server = FakeTelegram(respond)
    with pytest.raises(FormatChangedError):
        _send(server, LONG)
    assert server.texts() == render(LONG, MARKUP)[:2]  # 셋째 조각은 보내지 않는다


# --- 설정 ---


@pytest.mark.parametrize(
    ("token", "chat_id", "expected"),
    [(TOKEN, CHAT_ID, True), (TOKEN, None, False), (None, CHAT_ID, False), (None, None, False)],
)
def test_available_needs_both_token_and_chat_id(
    token: str | None, chat_id: str | None, expected: bool
) -> None:
    adapter = FakeTelegram().adapter(token=token, chat_id=chat_id)
    assert adapter.available() is expected and adapter.name == "telegram"


@pytest.mark.parametrize(("token", "chat_id"), [(TOKEN, None), (None, CHAT_ID)])
def test_send_unconfigured_raises_auth_without_calling(
    token: str | None, chat_id: str | None
) -> None:
    server = FakeTelegram()
    with pytest.raises(AuthError) as info:
        server.adapter(token=token, chat_id=chat_id).send(SHORT)
    assert server.requests == []
    assert TOKEN not in str(info.value) and CHAT_ID not in str(info.value)


# --- 비밀값 ---


def _assert_no_secrets(error: AdapterError, log: str) -> None:
    for text in (str(error), error.cause, error.operation, error.raw_response or "", log):
        assert TOKEN not in text and CHAT_ID not in text


@pytest.mark.parametrize(
    ("status", "code"),
    [(401, 401), (404, 404), (400, 400), (200, 429), (429, 429), (503, 503), (200, None)],
)
def test_secrets_are_not_left_in_errors_and_logs(
    status: int, code: int | None, caplog: pytest.LogCaptureFixture
) -> None:
    # 서버가 받은 토큰과 채팅 ID를 본문에 되돌려 주는 경우까지 본다
    payload: dict[str, Any] = {"description": f"bad bot{TOKEN} chat {CHAT_ID}", "url": SEND_PATH}
    if code is not None:
        payload |= {"ok": False, "error_code": code}
    server = FakeTelegram(_always(payload, status))
    with caplog.at_level(logging.DEBUG), pytest.raises(AdapterError) as info:
        _send(server)
    assert TOKEN in server.requests[0].url.path  # 요청에는 토큰이 실렸다
    if status != 429:  # HTTP 429의 오류는 응답 원문을 담지 않는다
        assert "bad bot" in (info.value.raw_response or "")
    _assert_no_secrets(info.value, caplog.text)


def test_token_secret_part_alone_is_masked() -> None:
    # 봇 ID를 뗀 토큰의 뒷부분만 되돌려 주는 응답이다
    part = TOKEN.partition(":")[2]
    payload = {"ok": False, "error_code": 400, "description": f"bad token {part}"}
    with pytest.raises(FormatChangedError) as info:
        _send(FakeTelegram(_always(payload, 400)))
    for text in (str(info.value), info.value.cause, info.value.raw_response or ""):
        assert part not in text
    assert "bad token" in info.value.cause


def test_short_token_part_is_not_masked() -> None:
    # 짧은 값까지 가리면 보통 글자가 가려진다
    server = FakeTelegram(_always({"ok": False, "error_code": 400, "description": "abc 오류"}, 400))
    with pytest.raises(FormatChangedError) as info:
        server.adapter(token="000000:abc").send(SHORT)
    assert info.value.cause == "400: abc 오류"


def test_secrets_are_not_left_in_non_json_error() -> None:
    server = FakeTelegram(lambda _request: httpx.Response(200, text=f"<p>{SEND_PATH} {CHAT_ID}"))
    with pytest.raises(FormatChangedError) as info:
        _send(server)
    _assert_no_secrets(info.value, "")


def test_network_error_log_has_no_secrets(caplog: pytest.LogCaptureFixture) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"연결 실패 {request.url} {CHAT_ID}", request=request)

    server = FakeTelegram(respond)
    with caplog.at_level(logging.DEBUG), pytest.raises(TemporaryError) as info:
        _send(server)
    assert "연결 실패" in caplog.text
    _assert_no_secrets(info.value, caplog.text)


def test_check_error_has_no_token(caplog: pytest.LogCaptureFixture) -> None:
    payload = {"ok": True, "result": {"username": f"bot{TOKEN}"}}
    with caplog.at_level(logging.DEBUG), pytest.raises(FormatChangedError) as info:
        FakeTelegram(_always(payload)).adapter().check()
    _assert_no_secrets(info.value, caplog.text)


def test_fixtures_have_no_token_like_values() -> None:
    paths = list(FIXTURES.glob("*.json"))
    assert paths
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\d{6,}:[\w-]{20,}", text)  # 봇 토큰 모양
        assert "/bot" not in text and "token" not in text.lower()


# --- 점검 ---


@pytest.mark.parametrize("chat_id", [CHAT_ID, None])
def test_check_calls_get_me_once(chat_id: str | None) -> None:
    server = FakeTelegram()
    server.adapter(chat_id=chat_id).check()  # 채팅 ID가 없어도 토큰은 점검한다
    (request,) = server.requests
    assert request.method == "GET" and request.url.path == f"/bot{TOKEN}/getMe"
    assert not request.url.query and not request.content


def test_check_without_token_raises_auth_without_calling() -> None:
    server = FakeTelegram()
    with pytest.raises(AuthError):
        server.adapter(token=None).check()
    assert server.requests == []


@pytest.mark.parametrize("code", [401, 404])
def test_check_wrong_token_raises_auth(code: int) -> None:
    server = FakeTelegram(_error(code))
    with pytest.raises(AuthError) as info:
        server.adapter().check()
    assert info.value.operation == "check" and len(server.requests) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"ok": True},
        {"ok": True, "result": True},
        {"ok": True, "result": {"is_bot": True}},
        {"ok": True, "result": {"id": "100000001"}},
        {"result": {"id": 100000001}},
    ],
)
def test_check_unexpected_shape_raises_format_changed(payload: Any) -> None:
    with pytest.raises(FormatChangedError) as info:
        FakeTelegram(_always(payload)).adapter().check()
    assert info.value.operation == "check"


@pytest.mark.parametrize(
    "respond",
    [_error(429), lambda _request: httpx.Response(429, text="Too Many Requests")],
)
def test_check_rate_limit_raises_temporary_without_retry(respond: Respond) -> None:
    server = FakeTelegram(respond)
    with pytest.raises(TemporaryError):
        server.adapter().check()
    assert len(server.requests) == 1 and server.sleeps == []
