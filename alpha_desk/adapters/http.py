"""공용 호출부. 시간 제한, 호출 간격, 재시도, 비밀값 가리기를 한곳에서 처리한다."""

import logging
import re
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Any

import httpx

from alpha_desk.domain import TemporaryError

logger = logging.getLogger(__name__)
# httpx는 요청마다 주소를 INFO로 남긴다. 인증키가 주소에 들어가는 제공자(DART)가 있어 끈다
logging.getLogger("httpx").setLevel(logging.WARNING)

TIMEOUT_SECONDS = 10.0
RETRY_DELAYS: tuple[float, ...] = (1.0, 2.0, 4.0)  # 쉬는 시간(초). 이만큼 다시 부른다
RAW_LIMIT = 2000  # 오류에 담는 원본 응답의 최대 글자 수
MASK = "***"

# 값을 모르는 비밀값(막 발급된 토큰 등)도 가리도록 JSON 항목 이름으로 한 번 더 거른다
_SECRET_FIELD = re.compile(
    r'("[^"]*(?:token|secret|appkey|api_?key|authorization|password)[^"]*"\s*:\s*")[^"]*"',
    re.IGNORECASE,
)


def sanitize(text: str, secrets: Iterable[str] = ()) -> str:
    """비밀값을 가리고 2,000자로 자른다. 잘린 비밀값이 남지 않게 가린 뒤에 자른다."""
    for secret in sorted(secrets, key=len, reverse=True):
        if secret:
            text = text.replace(secret, MASK)
    return _SECRET_FIELD.sub(rf'\g<1>{MASK}"', text)[:RAW_LIMIT]


class HttpCaller:
    """제공자 하나의 호출부. 어댑터가 하나를 만들어 모든 스레드가 함께 쓴다."""

    def __init__(
        self,
        adapter: str,
        min_interval: float,
        *,
        secrets: Iterable[str] = (),
        no_retry_statuses: Collection[int] = (),
        timeout: float = TIMEOUT_SECONDS,
        retry_delays: tuple[float, ...] = RETRY_DELAYS,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`no_retry_statuses`는 재시도하지 않을 상태 코드다(기본은 없음).

        한도가 아주 작거나(gold-api) 자동 요청을 차단하는(BLS) 제공자는 429를 다시 부르지 않는다.
        이 코드의 응답은 다른 응답처럼 그대로 돌려주고 판정은 어댑터가 한다.

        `timeout`은 호출 한 번의 제한 시간(초), `retry_delays`는 다시 부르기 전에 쉬는 시간이다.
        글을 만드는 데 오래 걸리고 한 번만 불러야 하는 제공자(Gemini)는 제한 시간을 늘리고
        `retry_delays=()`로 재시도를 끈다.
        """
        self.adapter = adapter
        self._min_interval = min_interval
        self._no_retry_statuses = frozenset(no_retry_statuses)
        self._retry_delays = tuple(retry_delays)
        self._secrets = {secret for secret in secrets if secret}
        self._client = httpx.Client(timeout=timeout, transport=transport)
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.Lock()
        # 호출 간격 잠금은 쉬는 동안 쥐고 있으므로 비밀값 목록은 따로 잠근다
        self._secrets_lock = threading.Lock()
        self._next_at = float("-inf")  # 다음 호출을 시작해도 되는 시각

    def add_secret(self, secret: str) -> None:
        """실행 중에 받은 비밀값(토큰)을 가릴 목록에 더한다."""
        if secret:
            with self._secrets_lock:
                self._secrets.add(secret)

    def sanitize(self, text: str) -> str:
        """오류와 수집 이력에 담을 글에서 이 제공자의 비밀값을 가리고 자른다."""
        with self._secrets_lock:
            secrets = tuple(self._secrets)
        return sanitize(text, secrets)

    def _wait_turn(self) -> None:
        # 잠금을 쥔 채로 쉬어야 다른 스레드도 간격을 지킨다
        with self._lock:
            wait = self._next_at - self._clock()
            if wait > 0:
                self._sleep(wait)
            self._next_at = self._clock() + self._min_interval

    def request(
        self,
        operation: str,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        data: Mapping[str, Any] | None = None,
        is_temporary: Callable[[httpx.Response], bool] | None = None,
    ) -> httpx.Response:
        """한 번 호출한다. 네트워크 오류, 시간 초과, HTTP 429, 5xx는 재시도한다.

        만들 때 `retry_delays=()`를 줬으면 다시 부르지 않고 바로 `TemporaryError`를 낸다.

        만들 때 `no_retry_statuses`로 정한 상태 코드는 재시도하지 않고 그대로 돌려준다.

        응답을 풀지 못하거나 리다이렉트가 끝나지 않는 등 httpx의 다른 요청 오류도 재시도한다.

        `is_temporary`는 HTTP 200으로 오는 한도 초과처럼 본문으로만 알 수 있는 일시 오류를
        어댑터가 알려 주는 함수다. 재시도가 끝나도 실패하면 `TemporaryError`를 낸다.
        그 밖의 응답은 상태 코드와 관계없이 그대로 돌려주고 판정은 어댑터가 한다.
        """
        for delay in (*self._retry_delays, None):
            self._wait_turn()
            raw = None
            try:
                response = self._client.request(
                    method, url, headers=headers, params=params, json=json, data=data
                )
            except httpx.RequestError as exc:
                cause = self.sanitize(f"{type(exc).__name__}: {exc}")
            else:
                status = response.status_code
                if status in self._no_retry_statuses:
                    return response
                if status == 429 or status >= 500:
                    cause = f"HTTP {status}"
                elif is_temporary is not None and is_temporary(response):
                    cause = f"일시 오류 응답(HTTP {status})"
                else:
                    return response
                raw = self.sanitize(response.text)
            if delay is None:
                break
            logger.warning("%s %s: %s, %.0f초 뒤 재시도", self.adapter, operation, cause, delay)
            self._sleep(delay)
        retries = len(self._retry_delays)
        if retries:
            cause = f"{retries}회 재시도 후 실패: {cause}"
        raise TemporaryError(self.adapter, operation, cause, raw)
