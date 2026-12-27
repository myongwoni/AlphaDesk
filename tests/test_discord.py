"""디스코드 어댑터 테스트.

응답 표본(`tests/fixtures/discord/`)은 실제 응답이 아니라 **문서 기준**으로 손으로 만들었다
(어댑터 명세 6.1절의 "알림 채널"). 표본의 ID는 가짜이고, 웹훅 주소와 토큰 자리는
`__URL__`, `__TOKEN__`으로 비워 두고 테스트가 채운다.
"""

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from alpha_desk.adapters.discord import LIMIT, MIN_INTERVAL, DiscordAdapter
from alpha_desk.adapters.http import MASK, RETRY_DELAYS
from alpha_desk.adapters.notify import units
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

FIXTURES = Path(__file__).parent / "fixtures" / "discord"
WEBHOOK_ID = "100000000000000001"
TOKEN = "tok_EN-For-Test_0123"
PATH = f"/api/webhooks/{WEBHOOK_ID}/{TOKEN}"
URL = f"https://discord.com{PATH}"

Respond = Callable[[httpx.Request], httpx.Response]


def _sample(name: str) -> Any:
    text = (FIXTURES / f"{name}.json").read_text(encoding="utf-8")
    return json.loads(text.replace("__URL__", URL).replace("__TOKEN__", TOKEN))


def _always(payload: Any, status: int = 200, headers: dict[str, str] | None = None) -> Respond:
    return lambda _request: httpx.Response(status, json=payload, headers=headers)


class FakeDiscord:
    """가짜 디스코드. `respond`가 없으면 POST에는 메시지, GET에는 웹훅 표본을 준다."""

    def __init__(self, respond: Respond | None = None) -> None:
        self.respond = respond
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.respond:
            return self.respond(request)
        return httpx.Response(
            200, json=_sample("message" if request.method == "POST" else "webhook")
        )

    def adapter(self, url: str | None = URL) -> DiscordAdapter:
        config = Config(_env_file=None, db_path="unused.db", discord_webhook_url=url)
        return DiscordAdapter(config, transport=httpx.MockTransport(self), sleep=self.sleeps.append)

    @property
    def contents(self) -> list[str]:
        return [json.loads(request.content)["content"] for request in self.requests]

    @property
    def waits(self) -> list[float]:
        """한도 초과로 기다린 시간. 호출 간격으로 쉰 것(1초 이하)은 뺀다."""
        return [seconds for seconds in self.sleeps if seconds > MIN_INTERVAL]


def _text(*lines: str, heading: str | None = None) -> MessageSection:
    return MessageSection(heading=heading, lines=lines, is_table=False)


def _table(*lines: str, heading: str | None = None) -> MessageSection:
    return MessageSection(heading=heading, lines=lines, is_table=True)


MESSAGE = Message(title="🧪 시험 발송", sections=(_text("알림 채널 연결 확인"),))
# 조각 셋으로 나뉘는 메시지
LONG_MESSAGE = Message(
    title="🚨 급등락",
    sections=tuple(_text("가" * 1500, heading=f"구역{index}") for index in range(3)),
)


def _assert_no_secret(*texts: str) -> None:
    for text in texts:
        assert URL not in text and TOKEN not in text and PATH not in text


def _error_texts(error: AdapterError) -> tuple[str, ...]:
    return (str(error), error.cause, error.operation, error.raw_response or "")


# --- 요청 ---


def test_send_posts_content_with_wait_and_user_agent() -> None:
    server = FakeDiscord()
    server.adapter().send(MESSAGE)
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request.method == "POST"
    assert str(request.url) == f"{URL}?wait=true"
    assert request.headers["User-Agent"] == "data-collector/0.1"
    assert json.loads(request.content) == {
        "content": "**🧪 시험 발송**\n알림 채널 연결 확인",
        "flags": 4,
        "allowed_mentions": {"parse": []},
    }


def test_send_accepts_discordapp_host() -> None:
    server = FakeDiscord()
    adapter = server.adapter(f"https://discordapp.com{PATH}")
    assert adapter.available() is True
    adapter.send(MESSAGE)
    assert server.requests[0].url.host == "discordapp.com"


# --- 서식 ---


def test_send_escapes_markdown_in_text_and_backticks_in_table() -> None:
    server = FakeDiscord()
    message = Message(
        title="📢 공시 · A_B*",
        sections=(
            _text(r"\ * _ ~ ` | > # [ ]", "@everyone 1+1=2 (정정)", heading="# 머리_글"),
            _table("CHG% NAME", "+1.5 `A_B*`"),
        ),
        url="https://example.com/view?rcp_no=1&a_b=[2]",
    )
    server.adapter().send(message)
    assert server.contents == [
        "**📢 공시 · A\\_B\\***\n\n"
        "\\# 머리\\_글\n"
        "\\\\ \\* \\_ \\~ \\` \\| \\> \\# \\[ \\]\n"
        "@everyone 1+1=2 (정정)\n\n"
        "```\nCHG% NAME\n+1.5 'A_B*'\n```\n"
        "https://example.com/view?rcp_no=1&a_b=[2]"  # 주소는 그대로 둔다
    ]


# --- 분할 발송 ---


def test_send_splits_long_message_and_posts_in_order() -> None:
    server = FakeDiscord()
    server.adapter().send(LONG_MESSAGE)
    contents = server.contents
    assert len(contents) == 3
    for index, content in enumerate(contents, start=1):
        assert content.startswith(f"**🚨 급등락 ({index}/3)**")
        assert f"구역{index - 1}" in content
        assert units(content) <= LIMIT
    assert all(request.url.params["wait"] == "true" for request in server.requests)


def test_send_stops_at_failed_chunk() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        if len(server.requests) == 2:
            return httpx.Response(400, json=_sample("error_50006"))
        return httpx.Response(200, json=_sample("message"))

    server = FakeDiscord(respond)
    with pytest.raises(FormatChangedError):
        server.adapter().send(LONG_MESSAGE)
    assert len(server.requests) == 2  # 셋째 조각은 보내지 않는다


# --- 오류 ---


@pytest.mark.parametrize(
    ("status", "sample"), [(401, "error_50027"), (403, "error_50027"), (404, "error_10015")]
)
def test_send_auth_statuses_raise_auth(status: int, sample: str) -> None:
    server = FakeDiscord(_always(_sample(sample), status))
    error = contract.check_auth(lambda: server.adapter().send(MESSAGE))
    assert error.adapter == "discord" and error.operation == "send"
    body = _sample(sample)
    assert error.cause == f"HTTP {status} · {body['code']}: {body['message']}"
    assert str(body["code"]) in (error.raw_response or "")
    assert len(server.requests) == 1 and server.sleeps == []  # 다시 부르지 않는다


@pytest.mark.parametrize("status", [400, 405, 413])
def test_send_other_4xx_raises_format_changed(status: int) -> None:
    server = FakeDiscord(_always(_sample("error_50006"), status))
    error = contract.check_missing_field(lambda: server.adapter().send(MESSAGE))
    assert error.cause == f"HTTP {status} · 50006: Cannot send an empty message"
    assert "50006" in (error.raw_response or "")
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    ("response", "cause"),
    [
        (httpx.Response(400, text="<html>Bad Request</html>"), "HTTP 400"),  # JSON이 아니다
        (httpx.Response(400, json=["오류"]), "HTTP 400"),
        (httpx.Response(400, json={"errors": {}}), "HTTP 400"),  # 둘 다 없다
        (httpx.Response(400, json={"code": 50035}), "HTTP 400 · 50035"),
        (httpx.Response(400, json={"code": True, "message": "줄\n바꿈"}), "HTTP 400 · 줄 바꿈"),
    ],
)
def test_send_error_cause_uses_code_and_message_when_present(
    response: httpx.Response, cause: str
) -> None:
    server = FakeDiscord(lambda _request: response)
    with pytest.raises(FormatChangedError) as info:
        server.adapter().send(MESSAGE)
    assert info.value.cause == cause


def test_send_error_cause_masks_secrets_and_is_cut() -> None:
    # 받은 주소를 `message`에 되돌려 주는 응답이다. 가린 뒤에 200자로 자른다
    payload = {"code": 50035, "message": f"Invalid {URL} {TOKEN} " + "가" * 300}
    server = FakeDiscord(_always(payload, 400))
    with pytest.raises(FormatChangedError) as info:
        server.adapter().send(MESSAGE)
    cause = info.value.cause
    assert cause.startswith(f"HTTP 400 · 50035: Invalid {MASK} {MASK} 가")
    assert len(cause) == 200
    _assert_no_secret(*_error_texts(info.value))


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(204),  # `wait=true`가 먹지 않았을 때의 응답
        httpx.Response(200, text="<html>ok</html>"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"content": "id가 없다"}),
        httpx.Response(200, json={"id": 200000000000000001}),  # ID는 문자열로 온다
    ],
)
def test_send_unexpected_success_shape_raises_format_changed(response: httpx.Response) -> None:
    server = FakeDiscord(lambda _request: response)
    with pytest.raises(FormatChangedError):
        server.adapter().send(MESSAGE)
    assert len(server.requests) == 1


def test_send_server_error_retries_then_temporary() -> None:
    server = FakeDiscord(_always({"message": "x"}, 503))
    error = contract.check_temporary(
        lambda: server.adapter().send(MESSAGE), lambda: len(server.requests)
    )
    assert "HTTP 503" in error.cause


def test_send_server_error_recovers_on_retry() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        if len(server.requests) == 1:
            return httpx.Response(502)
        return httpx.Response(200, json=_sample("message"))

    server = FakeDiscord(respond)
    server.adapter().send(MESSAGE)
    assert len(server.requests) == 2 and server.sleeps[0] == RETRY_DELAYS[0]


# --- 한도 초과 ---


def _limited_once(server: FakeDiscord, limited: httpx.Response) -> Respond:
    """첫 요청에만 429를 주고 다음부터는 성공을 준다."""

    def respond(_request: httpx.Request) -> httpx.Response:
        if len(server.requests) == 1:
            return limited
        return httpx.Response(200, json=_sample("message"))

    return respond


def test_send_waits_retry_after_of_body_then_resends() -> None:
    server = FakeDiscord()
    # 본문과 헤더가 다르면 소수 초까지 주는 본문을 쓴다
    limited = httpx.Response(429, json=_sample("rate_limited"), headers={"Retry-After": "3"})
    server.respond = _limited_once(server, limited)
    server.adapter().send(MESSAGE)
    assert server.waits == [2.5]
    assert len(server.requests) == 2 and server.contents[0] == server.contents[1]


@pytest.mark.parametrize(
    "limited",
    [
        httpx.Response(429, json={"message": "x"}, headers={"Retry-After": "3"}),
        # 디스코드 앞단의 차단 응답은 본문이 JSON이 아니다
        httpx.Response(429, text="error code: 1015", headers={"Retry-After": "3"}),
        httpx.Response(429, json={"retry_after": True}, headers={"Retry-After": "3"}),
    ],
)
def test_send_waits_retry_after_of_header_when_body_has_none(limited: httpx.Response) -> None:
    server = FakeDiscord()
    server.respond = _limited_once(server, limited)
    server.adapter().send(MESSAGE)
    assert server.waits == [3.0] and len(server.requests) == 2


def test_send_rate_limit_gives_up_after_two_resends() -> None:
    server = FakeDiscord(_always(_sample("rate_limited"), 429))
    with pytest.raises(TemporaryError) as info:
        server.adapter().send(LONG_MESSAGE)
    assert "429" in info.value.cause
    assert len(server.requests) == 3 and server.waits == [2.5, 2.5]  # 첫 조각에서 멈춘다


def test_send_does_not_wait_too_long_retry_after() -> None:
    server = FakeDiscord(_always({"retry_after": 3600.0, "global": True}, 429))
    with pytest.raises(TemporaryError):
        server.adapter().send(MESSAGE)
    assert len(server.requests) == 1 and server.waits == []


# --- 없는 웹훅 ---


def test_webhook_is_not_called_again_after_404() -> None:
    server = FakeDiscord(_always(_sample("error_10015"), 404))
    adapter = server.adapter()
    with pytest.raises(AuthError):
        adapter.send(MESSAGE)
    assert len(server.requests) == 1
    server.respond = None  # 웹훅이 되살아나도 부르지 않는다
    for call in (lambda: adapter.send(MESSAGE), adapter.check):
        with pytest.raises(AuthError) as info:
            call()
        assert "404" in info.value.cause
        _assert_no_secret(*_error_texts(info.value))
    assert len(server.requests) == 1
    assert adapter.available() is True


def test_check_404_also_stops_sending() -> None:
    server = FakeDiscord(_always(_sample("error_10015"), 404))
    adapter = server.adapter()
    with pytest.raises(AuthError):
        adapter.check()
    with pytest.raises(AuthError):
        adapter.send(MESSAGE)
    assert len(server.requests) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_webhook_is_called_again_after_other_auth_errors(status: int) -> None:
    server = FakeDiscord(_always(_sample("error_50027"), status))
    adapter = server.adapter()
    with pytest.raises(AuthError):
        adapter.send(MESSAGE)
    server.respond = None
    adapter.send(MESSAGE)
    assert len(server.requests) == 2


# --- 주소 ---

BAD_URLS = [
    f"http://discord.com{PATH}",  # https가 아니다
    f"https://example.com{PATH}",
    f"https://discord.com.example.com{PATH}",
    f"https://discord.com/api/webhooks/{WEBHOOK_ID}",  # 토큰이 없다
    f"https://discord.com/api/webhooks/abc/{TOKEN}",  # ID가 숫자가 아니다
    f"https://discord.com/api/channels/{WEBHOOK_ID}/{TOKEN}",
    f"{URL}?wait=true",
    f"{URL}/slack",
    f"x{URL}",
    TOKEN,
]


@pytest.mark.parametrize("url", BAD_URLS)
def test_bad_url_is_unavailable_and_warns_without_url(
    url: str, caplog: pytest.LogCaptureFixture
) -> None:
    server = FakeDiscord()
    with caplog.at_level(logging.DEBUG):
        adapter = server.adapter(url)
    assert adapter.available() is False
    assert "DISCORD_WEBHOOK_URL" in caplog.text and "미설정" in caplog.text
    for call in (lambda: adapter.send(MESSAGE), adapter.check):
        with pytest.raises(AuthError) as info:
            call()
        assert url not in "".join(_error_texts(info.value))
    assert server.requests == []
    assert url not in caplog.text and TOKEN not in caplog.text


def test_missing_url_is_unavailable_without_warning(caplog: pytest.LogCaptureFixture) -> None:
    server = FakeDiscord()
    with caplog.at_level(logging.DEBUG):
        adapter = server.adapter(None)
    assert adapter.available() is False and adapter.name == "discord"
    assert caplog.text == ""
    with pytest.raises(AuthError):
        adapter.send(MESSAGE)
    assert server.requests == []


# --- 비밀값 ---


@pytest.mark.parametrize("status", [401, 404, 429, 503, 400, 200, 204])
@pytest.mark.parametrize("call", ["send", "check"])
def test_url_and_token_are_not_left_in_errors_and_logs(
    status: int, call: str, caplog: pytest.LogCaptureFixture
) -> None:
    # 서버가 주소와 토큰을 본문에 되돌려 주는 경우까지 본다
    payload = {"message": f"bad webhook {URL}?wait=true", "token": TOKEN, "path": PATH}
    server = FakeDiscord(_always(payload, status, {"Retry-After": "2"}))
    adapter = server.adapter()
    with caplog.at_level(logging.DEBUG), pytest.raises(AdapterError) as info:
        adapter.send(MESSAGE) if call == "send" else adapter.check()
    assert str(server.requests[0].url).startswith(URL)
    _assert_no_secret(*_error_texts(info.value), caplog.text)


def test_network_error_has_no_url_in_error_and_log(caplog: pytest.LogCaptureFixture) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"연결 실패 {request.url}", request=request)

    server = FakeDiscord(respond)
    with caplog.at_level(logging.DEBUG), pytest.raises(TemporaryError) as info:
        server.adapter().send(MESSAGE)
    assert "연결 실패" in caplog.text and len(server.requests) == 1 + contract.RETRIES
    _assert_no_secret(*_error_texts(info.value), caplog.text)


def test_bad_url_is_masked_even_when_echoed() -> None:
    # 모양이 틀려 쓰지 않는 주소도 가릴 목록에는 들어 있다
    bad = f"{URL}/slack"
    config = Config(_env_file=None, db_path="unused.db", discord_webhook_url=bad)
    adapter = DiscordAdapter(config, transport=httpx.MockTransport(FakeDiscord()))
    assert adapter._caller.sanitize(f"주소 {bad}") == f"주소 {MASK}"


def test_fixtures_have_no_webhook_url_or_token() -> None:
    paths = list(FIXTURES.glob("*.json"))
    assert paths
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert "discord" not in text and "webhooks/" not in text and TOKEN not in text


# --- 점검 ---


def test_check_gets_webhook_once_without_sending() -> None:
    server = FakeDiscord()
    server.adapter().check()
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request.method == "GET" and str(request.url) == URL  # `wait`도 붙이지 않는다
    assert request.headers["User-Agent"] == "data-collector/0.1"
    assert request.content == b""


def test_check_masks_token_field_of_response() -> None:
    # 주소와 다른 토큰이 와도 항목 이름으로 가린다
    payload = _sample("webhook")
    del payload["id"]
    payload["token"] = "another-token-value"
    server = FakeDiscord(_always(payload))
    with pytest.raises(FormatChangedError) as info:
        server.adapter().check()
    error = info.value
    assert error.operation == "check" and "id" in error.cause
    raw = error.raw_response or ""
    assert "sample-webhook" in raw and f'"token":"{MASK}"' in raw.replace(" ", "")
    assert "another-token-value" not in raw
    _assert_no_secret(*_error_texts(error))


@pytest.mark.parametrize(
    ("status", "sample", "error_type"),
    [
        (401, "error_50027", AuthError),
        (404, "error_10015", AuthError),
        (400, "error_50006", FormatChangedError),
    ],
)
def test_check_error_statuses(status: int, sample: str, error_type: type[AdapterError]) -> None:
    server = FakeDiscord(_always(_sample(sample), status))
    with pytest.raises(error_type) as info:
        server.adapter().check()
    body = _sample(sample)
    assert info.value.cause == f"HTTP {status} · {body['code']}: {body['message']}"
    assert len(server.requests) == 1


def test_check_rate_limit_raises_temporary_without_waiting() -> None:
    server = FakeDiscord(_always(_sample("rate_limited"), 429))
    with pytest.raises(TemporaryError) as info:
        server.adapter().check()
    assert "429" in info.value.cause and "rate limited" in (info.value.raw_response or "")
    assert len(server.requests) == 1 and server.sleeps == []


def test_calls_keep_min_interval() -> None:
    server = FakeDiscord()
    adapter = server.adapter()
    adapter.send(MESSAGE)
    adapter.send(MESSAGE)
    # 가짜 시계가 없어 두 번째 호출 앞에서 간격 이하로 쉬는지만 본다
    assert len(server.sleeps) == 1 and 0 < server.sleeps[0] <= MIN_INTERVAL
