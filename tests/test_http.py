import logging
import threading

import httpx
import pytest

from alpha_desk.adapters.http import MASK, RAW_LIMIT, RETRY_DELAYS, HttpCaller, sanitize
from alpha_desk.domain import ErrorKind, TemporaryError

URL = "https://api.example.com/data"


class FakeTime:
    """기다리지 않는 시계. `sleep`이 시각을 앞으로 옮긴다."""

    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _caller(
    handler: httpx.MockTransport, fake: FakeTime, min_interval: float = 0.0, secrets: tuple = ()
) -> HttpCaller:
    return HttpCaller(
        "fake",
        min_interval,
        secrets=secrets,
        transport=handler,
        sleep=fake.sleep,
        clock=fake.clock,
    )


def _always(status: int, text: str = "") -> tuple[httpx.MockTransport, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, text=text)

    return httpx.MockTransport(handler), requests


def test_request_returns_response_and_passes_arguments() -> None:
    transport, requests = _always(200, '{"ok": true}')
    fake = FakeTime()
    response = _caller(transport, fake).request(
        "bars", "POST", URL, headers={"api-id": "ka10081"}, params={"p": "1"}, json={"a": 1}
    )
    assert response.json() == {"ok": True}
    assert requests[0].method == "POST" and requests[0].headers["api-id"] == "ka10081"
    assert requests[0].url.params["p"] == "1" and requests[0].content == b'{"a":1}'
    assert fake.sleeps == []


def test_request_keeps_min_interval_between_calls() -> None:
    transport, _ = _always(200)
    fake = FakeTime()
    caller = _caller(transport, fake, min_interval=0.5)
    caller.request("bars", "GET", URL)
    assert fake.sleeps == []  # 첫 호출은 기다리지 않는다
    fake.now += 0.2
    caller.request("bars", "GET", URL)
    assert fake.sleeps == pytest.approx([0.3])  # 남은 간격만 쉰다
    fake.now += 0.7
    caller.request("bars", "GET", URL)
    assert fake.sleeps == pytest.approx([0.3])  # 간격이 이미 지났다


@pytest.mark.parametrize("status", [429, 500, 503])
def test_request_retries_then_raises_temporary_error(status: int) -> None:
    transport, requests = _always(status, "busy")
    fake = FakeTime()
    with pytest.raises(TemporaryError) as info:
        _caller(transport, fake).request("bars", "GET", URL)
    assert len(requests) == 1 + len(RETRY_DELAYS)
    assert fake.sleeps == [1.0, 2.0, 4.0]
    error = info.value
    assert (error.adapter, error.operation, error.kind) == ("fake", "bars", ErrorKind.TEMPORARY)
    assert f"HTTP {status}" in error.cause and error.raw_response == "busy"


@pytest.mark.parametrize("exc_type", [httpx.ConnectError, httpx.ReadTimeout])
def test_request_retries_network_errors(exc_type: type[httpx.TransportError]) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise exc_type("연결 실패", request=request)

    fake = FakeTime()
    with pytest.raises(TemporaryError, match=exc_type.__name__) as info:
        _caller(httpx.MockTransport(handler), fake).request("bars", "GET", URL)
    assert calls == 4 and fake.sleeps == [1.0, 2.0, 4.0]
    assert info.value.raw_response is None


@pytest.mark.parametrize("exc_type", [httpx.DecodingError, httpx.TooManyRedirects])
def test_request_retries_other_request_errors(exc_type: type[httpx.RequestError]) -> None:
    # `TransportError`가 아닌 httpx 요청 오류도 그대로 새지 않고 일시 장애가 된다
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise exc_type("응답 처리 실패", request=request)

    fake = FakeTime()
    with pytest.raises(TemporaryError, match=exc_type.__name__):
        _caller(httpx.MockTransport(handler), fake).request("bars", "GET", URL)
    assert calls == 4 and fake.sleeps == [1.0, 2.0, 4.0]


def test_request_recovers_after_temporary_failure() -> None:
    statuses = iter([503, 429, 200])
    transport = httpx.MockTransport(lambda request: httpx.Response(next(statuses), text="ok"))
    fake = FakeTime()
    response = _caller(transport, fake).request("bars", "GET", URL)
    assert response.status_code == 200 and fake.sleeps == [1.0, 2.0]


@pytest.mark.parametrize("status", [400, 401, 404])
def test_request_does_not_retry_other_statuses(status: int) -> None:
    transport, requests = _always(status)
    fake = FakeTime()
    response = _caller(transport, fake).request("bars", "GET", URL)
    assert response.status_code == status and len(requests) == 1 and fake.sleeps == []


def test_request_does_not_retry_statuses_the_adapter_excludes() -> None:
    # 한도가 작거나 자동 요청을 차단하는 제공자는 429를 다시 부르지 않고 직접 판정한다
    transport, requests = _always(429, "slow down")
    fake = FakeTime()
    caller = HttpCaller(
        "fake", 0.0, no_retry_statuses=(429,), transport=transport, sleep=fake.sleep
    )
    response = caller.request("bars", "GET", URL)
    assert response.status_code == 429 and response.text == "slow down"
    assert len(requests) == 1 and fake.sleeps == []


def test_request_excluded_statuses_keep_other_retries() -> None:
    statuses = iter([503, 429])
    transport = httpx.MockTransport(lambda request: httpx.Response(next(statuses)))
    fake = FakeTime()
    caller = HttpCaller(
        "fake",
        0.0,
        no_retry_statuses=(429,),
        transport=transport,
        sleep=fake.sleep,
        clock=fake.clock,
    )
    assert caller.request("bars", "GET", URL).status_code == 429
    assert fake.sleeps == [1.0]  # 5xx는 그대로 재시도한다


@pytest.mark.parametrize("status", [429, 503])
def test_request_without_retry_delays_calls_once(status: int) -> None:
    # 글을 만드는 호출(Gemini)은 한 번만 부른다
    transport, requests = _always(status, "busy")
    fake = FakeTime()
    caller = HttpCaller(
        "fake", 0.0, retry_delays=(), transport=transport, sleep=fake.sleep, clock=fake.clock
    )
    with pytest.raises(TemporaryError) as info:
        caller.request("write", "POST", URL)
    assert len(requests) == 1 and fake.sleeps == []
    assert info.value.cause == f"HTTP {status}" and info.value.raw_response == "busy"


def test_request_without_retry_delays_raises_on_timeout_at_once() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("시간 초과", request=request)

    fake = FakeTime()
    caller = HttpCaller(
        "fake", 0.0, retry_delays=(), transport=httpx.MockTransport(handler), sleep=fake.sleep
    )
    with pytest.raises(TemporaryError, match="ReadTimeout"):
        caller.request("write", "POST", URL)
    assert calls == 1 and fake.sleeps == []


def test_request_uses_given_retry_delays() -> None:
    transport, requests = _always(500)
    fake = FakeTime()
    caller = HttpCaller(
        "fake", 0.0, retry_delays=(0.5,), transport=transport, sleep=fake.sleep, clock=fake.clock
    )
    with pytest.raises(TemporaryError, match="1회 재시도 후 실패"):
        caller.request("bars", "GET", URL)
    assert len(requests) == 2 and fake.sleeps == [0.5]


def _timeouts(request: httpx.Request) -> set[float]:
    return set(request.extensions["timeout"].values())


def test_request_uses_given_timeout() -> None:
    transport, requests = _always(200)
    HttpCaller("fake", 0.0, timeout=180, transport=transport).request("write", "POST", URL)
    assert _timeouts(requests[0]) == {180}


def test_request_default_timeout_is_ten_seconds() -> None:
    transport, requests = _always(200)
    _caller(transport, FakeTime()).request("bars", "GET", URL)
    assert _timeouts(requests[0]) == {10.0}


def test_request_retries_when_adapter_says_temporary() -> None:
    transport, requests = _always(200, '{"return_code": 5, "return_msg": "[1700:한도 초과]"}')
    fake = FakeTime()
    with pytest.raises(TemporaryError) as info:
        _caller(transport, fake).request(
            "bars", "POST", URL, is_temporary=lambda response: "[1700:" in response.text
        )
    assert len(requests) == 4
    assert "1700" in (info.value.raw_response or "")


def test_request_retry_waits_keep_min_interval() -> None:
    transport, _ = _always(500)
    fake = FakeTime()
    with pytest.raises(TemporaryError):
        _caller(transport, fake, min_interval=1.5).request("bars", "GET", URL)
    # 1초를 쉰 뒤에는 간격이 0.5초 남는다. 2초, 4초 뒤에는 남지 않는다
    assert fake.sleeps == pytest.approx([1.0, 0.5, 2.0, 4.0])


def test_error_masks_secrets_and_truncates() -> None:
    body = '{"appkey": "APPKEY-1", "msg": "TOKEN-2 거부"}' + "x" * 3000
    transport, _ = _always(500, body)
    caller = _caller(transport, FakeTime(), secrets=("APPKEY-1",))
    caller.add_secret("TOKEN-2")  # 실행 중에 받은 토큰
    with pytest.raises(TemporaryError) as info:
        caller.request("bars", "GET", URL)
    raw = info.value.raw_response
    assert raw is not None and len(raw) == RAW_LIMIT
    assert "APPKEY-1" not in raw and "TOKEN-2" not in raw and MASK in raw


def test_network_error_cause_masks_secrets() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"{request.url} 연결 실패", request=request)

    caller = _caller(httpx.MockTransport(handler), FakeTime(), secrets=("KEY-9",))
    with pytest.raises(TemporaryError) as info:
        caller.request("list", "GET", URL, params={"crtfc_key": "KEY-9"})
    assert "KEY-9" not in str(info.value) and MASK in info.value.cause


def test_request_url_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    # httpx는 요청 주소를 INFO로 남긴다. 주소에 든 인증키가 로그로 새지 않게 꺼 둔다
    transport, requests = _always(200)
    with caplog.at_level(logging.DEBUG):
        _caller(transport, FakeTime()).request("list", "GET", URL, params={"crtfc_key": "KEY-9"})
    assert "KEY-9" in str(requests[0].url)
    assert "KEY-9" not in caplog.text and URL not in caplog.text


def test_sanitize_masks_secret_named_fields_without_known_value() -> None:
    text = '{"token": "abc.def", "expires_dt": "20261227", "SecretKey":"zzz", "stk_cd": "005930"}'
    cleaned = sanitize(text)
    assert "abc.def" not in cleaned and "zzz" not in cleaned
    assert '"expires_dt": "20261227"' in cleaned and '"stk_cd": "005930"' in cleaned


def test_sanitize_masks_before_truncating() -> None:
    text = "x" * (RAW_LIMIT - 3) + "SECRET"
    cleaned = sanitize(text, ["SECRET", ""])
    assert cleaned == "x" * (RAW_LIMIT - 3) + MASK


def test_secrets_can_be_added_while_sanitizing() -> None:
    """다른 스레드가 토큰을 더하는 동안 가려도 순회 중 변경 오류가 나지 않는다."""
    caller = _caller(_always(200)[0], FakeTime(), secrets=("KEY-0",))
    errors: list[RuntimeError] = []

    def add() -> None:
        for count in range(500):
            caller.add_secret(f"TOKEN-{count}")

    def clean() -> None:
        try:
            for _ in range(200):
                assert "KEY-0" not in caller.sanitize("KEY-0 거부")
        except RuntimeError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=add), *(threading.Thread(target=clean) for _ in range(4))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert caller.sanitize("TOKEN-499 거부") == f"{MASK} 거부"
