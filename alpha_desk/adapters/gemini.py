"""Gemini 어댑터(문장 작성). 어댑터 명세(DG01) 6.1절의 "뉴스와 AI"를 따른다.

보낸 글과 받은 글은 로그에 남기지 않는다. 글 만들기가 5xx로 실패했을 때만 두 번까지 다시 부른다.
"""

import json
import logging
import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from alpha_desk.adapters.http import HttpCaller
from alpha_desk.config import Config
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    FormatChangedError,
    NotSupportedError,
    TemporaryError,
)

logger = logging.getLogger(__name__)

HOST = "https://generativelanguage.googleapis.com/v1beta"
INTERACTIONS_PATH = "/interactions"
MODELS_PATH = "/models"
KEY_HEADER = "x-goog-api-key"

MIN_INTERVAL = 1.0  # 호출 간격(초). 하루 몇 번만 부르므로 넉넉히 둔다
TIMEOUT_SECONDS = 180.0  # 큰 모델은 한 번에 95초가 걸렸다
RATE_LIMITED = 429
SERVER_ERRORS = range(500, 600)
# 글 만들기가 5xx일 때 다시 부르기 전에 쉬는 시간(초). 503이 잦고 1.5~3초 만에 돌아온다
WRITE_RETRY_DELAYS: tuple[float, ...] = (10.0, 30.0)
AUTH_STATUSES = (401, 403)
SAFETY_PREFIX = "safety"  # 안전 차단은 400에 `error.code`가 이 글자로 시작한다
COMPLETED = "completed"
OUTPUT_STEP = "model_output"  # 본문이 든 단계. 앞에 `thought` 단계가 올 수 있다
MODEL_PREFIX = "models/"  # 모델 목록의 이름은 `models/gemini-helium` 꼴이다
MODELS_PAGE_SIZE = 1000
MODELS_MAX_PAGES = 5  # 한 쪽에 다 오는 것을 확인했다. 쪽이 나뉘어도 여기까지만 따라간다
CAUSE_LIMIT = 200  # 원인에 담는 오류 문구의 최대 글자 수


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _error_detail(response: httpx.Response) -> tuple[str, str]:
    """오류 본문의 (`code`, `message`). 본문은 객체일 수도, 배열로 감싸여 있을 수도 있다.

    `code`가 글자가 아니면(HTTP 상태 숫자) `status`(`UNAUTHENTICATED`)를 대신 쓴다.
    """
    payload = _json(response)
    if isinstance(payload, list) and payload:
        payload = payload[0]
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return "", ""
    code = error.get("code")
    if not isinstance(code, str):
        code = error.get("status")
    message = error.get("message")
    return (code if isinstance(code, str) else ""), (message if isinstance(message, str) else "")


class GeminiAdapter:
    """Interactions API로 글을 만든다. 모델은 `GEMINI_MODEL` 하나만 쓴다."""

    name = "gemini"

    def __init__(
        self,
        config: Config,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api_key = config.gemini_api_key
        self.model = config.gemini_model
        self._sleep = sleep
        self._caller = HttpCaller(
            self.name,
            MIN_INTERVAL,
            secrets=[self._api_key or ""],
            # 한도와 시간을 아끼려고 공용 호출부는 다시 부르지 않는다. 429와 5xx는 그대로 받아
            # 여기서 판정하고(`_failure`), 5xx만 `_request`가 다시 부른다
            no_retry_statuses=(RATE_LIMITED, *SERVER_ERRORS),
            timeout=TIMEOUT_SECONDS,
            retry_delays=(),
            transport=transport,
            sleep=sleep,
        )

    def available(self) -> bool:
        return bool(self._api_key)

    def check(self) -> None:
        """글을 만들지 않고 모델 목록에 `GEMINI_MODEL`이 있는지만 본다."""
        operation = "check"
        target = MODEL_PREFIX + self.model
        params: dict[str, Any] = {"pageSize": MODELS_PAGE_SIZE}
        for _ in range(MODELS_MAX_PAGES):
            response = self._request(operation, "GET", MODELS_PATH, params=params)
            payload = _json(response)
            models = payload.get("models") if isinstance(payload, dict) else None
            if not isinstance(models, list):
                raise self._format_changed(
                    operation, "응답에 models 목록이 없습니다", response.text
                )
            if any(isinstance(model, dict) and model.get("name") == target for model in models):
                return
            token = payload.get("nextPageToken")
            if not isinstance(token, str) or not token:
                raise NotSupportedError(
                    self.name, operation, f"모델 목록에 {self.model}이 없습니다"
                )
            params = {"pageSize": MODELS_PAGE_SIZE, "pageToken": token}
        raise self._format_changed(
            operation, f"모델 목록이 {MODELS_MAX_PAGES}쪽을 넘습니다", response.text
        )

    def write(
        self, prompt: str, *, system: str | None = None, schema: Mapping[str, Any] | None = None
    ) -> str:
        """글을 만들어 돌려준다. `schema`를 주면 JSON 객체로 읽히는 글자인지 확인한다.

        5xx면 10초, 30초를 쉬고 두 번까지 다시 부른다. 그 밖의 실패는 다시 부르지 않는다.
        """
        operation = "write"
        # `store: false`: 보낸 글과 받은 글을 제공자 쪽에 대화로 남기지 않는다
        body: dict[str, Any] = {"model": self.model, "input": prompt, "store": False}
        if system:
            body["system_instruction"] = system
        if schema is not None:
            body["response_format"] = {
                "type": "text",
                "mime_type": "application/json",
                "schema": dict(schema),
            }
        response = self._request(
            operation, "POST", INTERACTIONS_PATH, body=body, retry_delays=WRITE_RETRY_DELAYS
        )
        text = self._output_text(operation, response)
        if schema is not None:
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if not isinstance(parsed, dict):
                # 응답 앞쪽은 생각 단계의 서명이라, 원본으로는 읽지 못한 글을 남긴다
                raise self._format_changed(operation, "받은 글이 JSON 객체가 아닙니다", text)
        return text

    # --- 호출과 오류 판정 ---

    def _request(
        self,
        operation: str,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        retry_delays: tuple[float, ...] = (),
    ) -> httpx.Response:
        """부른다. 200이 아니면 어댑터 오류로 바꾼다.

        시간 초과와 네트워크 오류는 공용 호출부가 일시 오류로 낸다(다시 부르지 않는다).
        5xx면 `retry_delays`만큼 쉬고 다시 부른다. 그 밖의 오류는 바로 낸다.
        """
        if not self._api_key:
            raise AuthError(self.name, operation, "API 키가 설정되지 않았습니다")
        for delay in (*retry_delays, None):
            response = self._caller.request(
                operation,
                method,
                HOST + path,
                headers={KEY_HEADER: self._api_key},
                params=params,
                json=body,
            )
            if response.status_code == 200:
                return response
            error = self._failure(operation, response)
            if delay is None or response.status_code not in SERVER_ERRORS:
                break
            # 원인은 가린 오류 문구뿐이다. 보낸 글은 들어 있지 않다
            logger.warning("%s %s: %s, %.0f초 뒤 재시도", self.name, operation, error.cause, delay)
            self._sleep(delay)
        raise error

    def _output_text(self, operation: str, response: httpx.Response) -> str:
        """`model_output` 단계의 `text`를 이어 붙인다. 모양이 다르면 형식 변경이다."""
        payload = _json(response)
        if not isinstance(payload, dict):
            raise self._format_changed(operation, "응답이 JSON 객체가 아닙니다", response.text)
        status = payload.get("status")
        if status != COMPLETED:
            shown = self._caller.sanitize(repr(status))[:CAUSE_LIMIT]
            raise self._format_changed(
                operation, f"status가 {COMPLETED}가 아닙니다: {shown}", response.text
            )
        steps = payload.get("steps")
        if not isinstance(steps, list):
            raise self._format_changed(operation, "응답에 steps 목록이 없습니다", response.text)
        texts: list[str] = []
        for step in steps:
            if not isinstance(step, dict) or step.get("type") != OUTPUT_STEP:
                continue
            content = step.get("content")
            if not isinstance(content, list):
                raise self._format_changed(
                    operation, f"{OUTPUT_STEP} 단계에 content 목록이 없습니다", response.text
                )
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "text":
                    continue
                text = part.get("text")
                if not isinstance(text, str):
                    raise self._format_changed(
                        operation, "text 항목이 글자가 아닙니다", response.text
                    )
                texts.append(text)
        joined = "".join(texts)
        if not joined.strip():
            raise self._format_changed(
                operation, f"{OUTPUT_STEP} 단계에 글이 없습니다", response.text
            )
        return joined

    def _format_changed(self, operation: str, cause: str, raw: str) -> FormatChangedError:
        return FormatChangedError(self.name, operation, cause, self._caller.sanitize(raw))

    def _failure(self, operation: str, response: httpx.Response) -> AdapterError:
        """200이 아닌 응답을 오류로 바꾼다. 원인에 `error.code`와 문구를 담는다."""
        status = response.status_code
        code, message = _error_detail(response)
        cause = f"HTTP {status} {code}".strip()
        if message:
            # 받은 키를 되돌려 적는 응답에 대비해 가린 뒤에 자른다
            cause = f"{cause}: {self._caller.sanitize(message)[:CAUSE_LIMIT]}"
        error: type[AdapterError]
        if status in AUTH_STATUSES:
            error = AuthError
        elif status == 404 or (status == 400 and code.startswith(SAFETY_PREFIX)):
            # 없는 모델과 안전 차단은 다시 불러도 같다. 이력에만 남긴다
            error = NotSupportedError
        elif status == RATE_LIMITED:
            cause += "(재시도하지 않음)"
            error = TemporaryError
        elif status in SERVER_ERRORS:
            error = TemporaryError
        else:
            error = FormatChangedError
        return error(
            self.name, operation, self._caller.sanitize(cause), self._caller.sanitize(response.text)
        )
