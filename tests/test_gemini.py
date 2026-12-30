import contextlib
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx
import pytest

from alpha_desk.adapters.gemini import MIN_INTERVAL, TIMEOUT_SECONDS, GeminiAdapter
from alpha_desk.config import Config
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    FormatChangedError,
    NotSupportedError,
    TemporaryError,
)

# 응답 표본은 실제 응답(2026-12-30)을 줄인 것이다. 생각 단계의 서명만 짧게 바꿨다
FIXTURES = Path(__file__).parent / "fixtures" / "gemini"
API_KEY = "TEST_GEMINI_KEY_0123456789"  # 가짜 값이다
MODEL = "gemini-helium"
INTERACTIONS_PATH = "/v1beta/interactions"
MODELS_PATH = "/v1beta/models"
PROMPT = "## Apple (AAPL)\n1. 시험 제목\n   시험 요약문"
SYSTEM = "너는 주식 뉴스 요약 도우미다."
SCHEMA = {
    "type": "object",
    "properties": {"stocks": {"type": "array", "items": {"type": "object"}}},
    "required": ["stocks"],
}

Respond = Callable[[httpx.Request], httpx.Response]


def _sample(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _always(payload: Any, status: int = 200) -> Respond:
    return lambda _request: httpx.Response(status, json=payload)


def _output(*texts: Any) -> dict[str, Any]:
    """생각 단계 뒤에 본문 단계가 오는 응답. `texts`가 본문 단계의 글 조각이다."""
    content = [{"text": text, "type": "text"} for text in texts]
    return {
        "status": "completed",
        "steps": [
            {"signature": "SHORTENED", "type": "thought"},
            {"content": content, "type": "model_output"},
        ],
    }


class FakeGemini:
    """가짜 Gemini. `respond`가 없으면 주소에 맞는 성공 표본을 준다."""

    def __init__(self, respond: Respond | None = None) -> None:
        self.respond = respond
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "generativelanguage.googleapis.com"
        if self.respond:
            return self.respond(request)
        name = "models" if request.url.path == MODELS_PATH else "interaction_helium"
        return httpx.Response(200, content=(FIXTURES / f"{name}.json").read_bytes())

    def adapter(self, api_key: str | None = API_KEY, model: str = MODEL) -> GeminiAdapter:
        config = Config(
            _env_file=None, db_path="unused.db", gemini_api_key=api_key, gemini_model=model
        )
        return GeminiAdapter(config, transport=httpx.MockTransport(self), sleep=self.sleeps.append)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]


def _write(server: FakeGemini, schema: dict[str, Any] | None = None) -> str:
    return server.adapter().write(PROMPT, system=SYSTEM, schema=schema)


# --- 요청 ---


def test_write_posts_interaction_with_schema() -> None:
    server = FakeGemini()
    server.adapter().write(PROMPT, system=SYSTEM, schema=SCHEMA)
    (request,) = server.requests
    assert request.method == "POST" and request.url.path == INTERACTIONS_PATH
    assert not request.url.query  # 키는 주소가 아니라 헤더로 보낸다
    assert request.headers["x-goog-api-key"] == API_KEY
    assert server.bodies() == [
        {
            "model": MODEL,
            "input": PROMPT,
            "store": False,
            "system_instruction": SYSTEM,
            "response_format": {"type": "text", "mime_type": "application/json", "schema": SCHEMA},
        }
    ]


@pytest.mark.parametrize("system", [None, ""])
def test_write_without_system_and_schema_sends_minimal_body(system: str | None) -> None:
    server = FakeGemini(_always(_output("한 문장이다.")))
    assert server.adapter().write(PROMPT, system=system) == "한 문장이다."
    assert server.bodies() == [{"model": MODEL, "input": PROMPT, "store": False}]


def test_write_accepts_read_only_mapping_schema() -> None:
    server = FakeGemini()
    server.adapter().write(PROMPT, schema=MappingProxyType(SCHEMA))
    assert server.bodies()[0]["response_format"]["schema"] == SCHEMA


def test_model_is_gemini_model_setting() -> None:
    server = FakeGemini()
    adapter = server.adapter(model="gemini-3.5-flash-lite")
    assert adapter.model == "gemini-3.5-flash-lite" and adapter.name == "gemini"
    adapter.write(PROMPT)
    assert server.bodies()[0]["model"] == "gemini-3.5-flash-lite"


def test_caller_uses_long_timeout() -> None:
    adapter = FakeGemini().adapter()
    assert adapter._caller._client.timeout == httpx.Timeout(TIMEOUT_SECONDS)
    assert TIMEOUT_SECONDS == 180.0


# --- 응답 ---


@pytest.mark.parametrize("name", ["interaction_helium", "interaction_lite"])
def test_write_returns_model_output_text_after_thought_step(name: str) -> None:
    sample = _sample(name)
    assert sample["steps"][0]["type"] == "thought"  # 표본의 첫 단계는 생각 단계다
    server = FakeGemini(_always(sample))
    text = _write(server, SCHEMA)
    assert text == sample["steps"][1]["content"][0]["text"]
    assert [stock["code"] for stock in json.loads(text)["stocks"]] == ["AAPL", "JPM"]
    assert len(server.requests) == 1


def test_write_joins_text_parts_and_skips_other_parts() -> None:
    payload = _output("앞 문장. ", "뒤 문장.")
    payload["steps"][1]["content"].insert(1, {"type": "image", "data": "x"})
    payload["steps"].append(
        {"content": [{"text": " 덧붙임.", "type": "text"}], "type": "model_output"}
    )
    assert _write(FakeGemini(_always(payload))) == "앞 문장. 뒤 문장. 덧붙임."


@pytest.mark.parametrize(
    "text", ["요약할 수 없습니다.", '{"stocks": [', '["AAPL"]', '"글자"', "12"]
)
def test_write_with_schema_non_json_object_is_format_changed(text: str) -> None:
    server = FakeGemini(_always(_output(text)))
    with pytest.raises(FormatChangedError) as info:
        _write(server, SCHEMA)
    assert info.value.operation == "write" and "JSON" in info.value.cause
    assert info.value.raw_response == text  # 서명이 아니라 읽지 못한 글을 남긴다
    assert len(server.requests) == 1


def test_write_without_schema_does_not_parse_json() -> None:
    assert _write(FakeGemini(_always(_output("JSON이 아닌 문장")))) == "JSON이 아닌 문장"


def _without_output_step() -> dict[str, Any]:
    payload = _output("글")
    del payload["steps"][1]
    return payload


@pytest.mark.parametrize(
    "respond",
    [
        lambda _request: httpx.Response(200, text="<html>점검 중</html>"),
        _always([_output("글")]),
        _always(_output("글") | {"status": "failed"}),
        _always(_output("글") | {"status": "in_progress"}),
        _always({"steps": _output("글")["steps"]}),  # `status`가 없다
        _always({"status": "completed"}),  # `steps`가 없다
        _always({"status": "completed", "steps": {}}),
        _always(_without_output_step()),  # 생각 단계뿐이다
        _always({"status": "completed", "steps": [{"type": "model_output"}]}),
        _always(_output()),  # 글 조각이 없다
        _always(_output("  ")),
        _always(_output(None)),
        _always(_output(12)),
    ],
)
def test_write_unexpected_shape_is_format_changed(respond: Respond) -> None:
    server = FakeGemini(respond)
    with pytest.raises(FormatChangedError) as info:
        _write(server)
    assert info.value.adapter == "gemini" and info.value.raw_response is not None
    assert len(server.requests) == 1


# --- 오류 구분 ---


@pytest.mark.parametrize("status", [401, 403])
def test_write_wrapped_auth_error_is_auth(status: int) -> None:
    # 실제 응답 기준 표본이다. 본문이 배열로 감싸여 온다
    server = FakeGemini(_always(_sample("error_401"), status))
    with pytest.raises(AuthError) as info:
        _write(server)
    assert info.value.cause == (
        f"HTTP {status} UNAUTHENTICATED: API key not valid. Please pass a valid API key."
    )
    assert info.value.adapter == "gemini" and info.value.operation == "write"
    assert len(server.requests) == 1


def test_write_unknown_model_is_not_supported() -> None:
    server = FakeGemini(_always(_sample("error_404"), 404))
    with pytest.raises(NotSupportedError) as info:
        _write(server)
    assert info.value.cause.startswith("HTTP 404 not_found: Model 'gemini-0.0-none' not found.")
    assert "not_found" in (info.value.raw_response or "")
    assert len(server.requests) == 1


@pytest.mark.parametrize("code", ["safety", "safety_blocked"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_write_safety_block_is_not_supported(code: str, wrapped: bool) -> None:
    payload: Any = {"error": {"code": code, "message": "blocked"}}
    server = FakeGemini(_always([payload] if wrapped else payload, 400))
    with pytest.raises(NotSupportedError) as info:
        _write(server)
    assert info.value.cause == f"HTTP 400 {code}: blocked"
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    "respond",
    [
        _always({"error": {"code": "invalid_request", "message": "bad schema"}}, 400),
        _always({"error": {"code": 400, "status": "INVALID_ARGUMENT"}}, 400),
        _always({"error": "safety"}, 400),  # `error`가 객체가 아니다
        _always([], 400),
        lambda _request: httpx.Response(400, text="Bad Request"),
        _always({"error": {"code": "safety"}}, 409),  # 400이 아니면 안전 차단으로 보지 않는다
    ],
)
def test_write_other_client_error_is_format_changed(respond: Respond) -> None:
    server = FakeGemini(respond)
    with pytest.raises(FormatChangedError) as info:
        _write(server)
    assert info.value.cause.startswith("HTTP 4") and info.value.raw_response is not None
    assert len(server.requests) == 1


@pytest.mark.parametrize("code", ["rate_limit_exceeded", "quota_exceeded"])
def test_write_rate_limit_is_temporary_with_code_and_no_retry(code: str) -> None:
    server = FakeGemini(_always({"error": {"code": code, "message": "slow down"}}, 429))
    with pytest.raises(TemporaryError) as info:
        _write(server)
    assert info.value.cause == f"HTTP 429 {code}: slow down(재시도하지 않음)"
    assert len(server.requests) == 1 and server.sleeps == []


def test_write_rate_limit_without_json_body_is_temporary() -> None:
    server = FakeGemini(lambda _request: httpx.Response(429, text="Too Many Requests"))
    with pytest.raises(TemporaryError) as info:
        _write(server)
    assert info.value.cause == "HTTP 429(재시도하지 않음)"
    assert len(server.requests) == 1


@pytest.mark.parametrize("status", [500, 503])
def test_write_server_error_is_retried_twice_then_temporary_with_code(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    payload = {"error": {"code": "service_unavailable", "message": "overloaded"}}
    server = FakeGemini(_always(payload, status))
    with caplog.at_level(logging.WARNING), pytest.raises(TemporaryError) as info:
        _write(server)
    assert info.value.cause == f"HTTP {status} service_unavailable: overloaded"
    assert "service_unavailable" in (info.value.raw_response or "")
    # 10초, 30초를 쉬고 두 번 더 부른다. 사이의 짧은 쉼은 호출 간격이다
    assert len(server.requests) == 3
    assert [seconds for seconds in server.sleeps if seconds > MIN_INTERVAL] == [10.0, 30.0]
    assert PROMPT not in caplog.text and SYSTEM not in caplog.text


def test_write_server_error_recovers_on_retry() -> None:
    payload = {"error": {"code": "service_unavailable", "message": "overloaded"}}
    responses = [httpx.Response(503, json=payload), httpx.Response(200, json=_output("글"))]
    server = FakeGemini(lambda _request: responses.pop(0))
    assert _write(server) == "글"
    assert len(server.requests) == 2
    assert [seconds for seconds in server.sleeps if seconds > MIN_INTERVAL] == [10.0]


def test_write_timeout_is_temporary_without_retry() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("시간 초과", request=request)

    server = FakeGemini(respond)
    with pytest.raises(TemporaryError) as info:
        _write(server)
    assert "ReadTimeout" in info.value.cause
    assert len(server.requests) == 1 and server.sleeps == []


# --- 설정 ---


@pytest.mark.parametrize(("api_key", "expected"), [(API_KEY, True), (None, False)])
def test_available_needs_api_key(api_key: str | None, expected: bool) -> None:
    assert FakeGemini().adapter(api_key=api_key).available() is expected


@pytest.mark.parametrize("operation", ["write", "check"])
def test_unconfigured_raises_auth_without_calling(operation: str) -> None:
    server = FakeGemini()
    adapter = server.adapter(api_key=None)
    with pytest.raises(AuthError) as info:
        adapter.write(PROMPT) if operation == "write" else adapter.check()
    assert info.value.operation == operation and server.requests == []


# --- 비밀값과 로그 ---


def _assert_no_secrets(error: AdapterError, log: str) -> None:
    for text in (str(error), error.cause, error.operation, error.raw_response or "", log):
        assert API_KEY not in text


@pytest.mark.parametrize("status", [200, 400, 401, 404, 429, 503])
def test_key_is_not_left_in_errors_and_logs(status: int, caplog: pytest.LogCaptureFixture) -> None:
    # 서버가 받은 키를 본문에 되돌려 주는 경우까지 본다
    payload = {"error": {"code": "bad", "message": f"bad key {API_KEY}"}, "key": API_KEY}
    server = FakeGemini(_always(payload, status))
    with caplog.at_level(logging.DEBUG), pytest.raises(AdapterError) as info:
        _write(server)
    assert server.requests[0].headers["x-goog-api-key"] == API_KEY  # 요청에는 키가 실렸다
    assert "bad key" in (info.value.raw_response or "")
    _assert_no_secrets(info.value, caplog.text)


def test_network_error_has_no_key(caplog: pytest.LogCaptureFixture) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"연결 실패 {API_KEY}", request=request)

    server = FakeGemini(respond)
    with caplog.at_level(logging.DEBUG), pytest.raises(TemporaryError) as info:
        _write(server)
    assert "연결 실패" in info.value.cause and len(server.requests) == 1
    _assert_no_secrets(info.value, caplog.text)


@pytest.mark.parametrize(
    "respond",
    [
        None,
        _always(_output("요약할 수 없습니다.")),
        _always({"error": {"code": "rate_limit_exceeded"}}, 429),
        _always({"error": {"code": "internal"}}, 500),
    ],
)
def test_sent_and_received_text_is_not_logged(
    respond: Respond | None, caplog: pytest.LogCaptureFixture
) -> None:
    server = FakeGemini(respond)
    with caplog.at_level(logging.DEBUG), contextlib.suppress(AdapterError):
        _write(server, SCHEMA)
    for text in ("시험 제목", "시험 요약문", SYSTEM, "애플은", "요약할 수 없습니다"):
        assert text not in caplog.text


def test_fixtures_have_no_key_like_values() -> None:
    paths = list(FIXTURES.glob("*.json"))
    assert len(paths) == 5
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert "AIza" not in text and "x-goog-api-key" not in text.lower()
        assert not re.search(r"[A-Za-z0-9_+/=-]{40,}", text)  # 긴 키나 서명이 남지 않았다


# --- 점검 ---


def test_check_lists_models_once_without_writing() -> None:
    server = FakeGemini()
    server.adapter().check()
    (request,) = server.requests
    assert request.method == "GET" and request.url.path == MODELS_PATH
    assert dict(request.url.params) == {"pageSize": "1000"}
    assert request.headers["x-goog-api-key"] == API_KEY and not request.content


def test_check_missing_model_is_not_supported() -> None:
    server = FakeGemini()
    with pytest.raises(NotSupportedError) as info:
        server.adapter(model="gemini-0.0-none").check()
    assert info.value.operation == "check" and "gemini-0.0-none" in info.value.cause
    assert len(server.requests) == 1


def test_check_does_not_match_partial_model_name() -> None:
    with pytest.raises(NotSupportedError):
        FakeGemini().adapter(model="gemini-heli").check()


def test_check_follows_next_page_token() -> None:
    models = _sample("models")["models"]

    def respond(request: httpx.Request) -> httpx.Response:
        if "pageToken" not in request.url.params:
            return httpx.Response(200, json={"models": models[:2], "nextPageToken": "NEXT"})
        return httpx.Response(200, json={"models": models[2:]})

    server = FakeGemini(respond)
    server.adapter().check()
    assert [dict(request.url.params) for request in server.requests] == [
        {"pageSize": "1000"},
        {"pageSize": "1000", "pageToken": "NEXT"},
    ]


def test_check_endless_pages_is_format_changed() -> None:
    server = FakeGemini(_always({"models": [], "nextPageToken": "NEXT"}))
    with pytest.raises(FormatChangedError):
        server.adapter().check()
    assert len(server.requests) == 5


@pytest.mark.parametrize(
    "respond",
    [
        lambda _request: httpx.Response(200, text="<html>"),
        _always([]),
        _always({}),
        _always({"models": {"name": "models/gemini-helium"}}),
    ],
)
def test_check_unexpected_shape_is_format_changed(respond: Respond) -> None:
    server = FakeGemini(respond)
    with pytest.raises(FormatChangedError) as info:
        server.adapter().check()
    assert info.value.operation == "check" and len(server.requests) == 1


def test_check_wrong_key_is_auth() -> None:
    server = FakeGemini(_always(_sample("error_401"), 401))
    with pytest.raises(AuthError) as info:
        server.adapter().check()
    assert info.value.operation == "check" and len(server.requests) == 1


@pytest.mark.parametrize("status", [429, 503])
def test_check_temporary_error_is_not_retried(status: int) -> None:
    server = FakeGemini(_always({"error": {"code": "unavailable"}}, status))
    with pytest.raises(TemporaryError):
        server.adapter().check()
    assert len(server.requests) == 1 and server.sleeps == []
