"""텔레그램 어댑터(알림 발송). 어댑터 명세(DG01) 6.1절의 "알림 채널"을 따른다.

공식 문서로만 확인한 내용이다. 실제 발송으로 확인한 뒤 고칠 수 있다.
"""

import time
from collections.abc import Callable
from typing import Any

import httpx

from alpha_desk.adapters.http import HttpCaller
from alpha_desk.adapters.notify import (
    RATE_LIMITED,
    Markup,
    header_retry_after,
    render,
    send_chunks,
)
from alpha_desk.config import Config
from alpha_desk.domain import (
    AuthError,
    FormatChangedError,
    Message,
    TemporaryError,
)

HOST = "https://api.telegram.org"
SEND_METHOD = "sendMessage"
CHECK_METHOD = "getMe"

MIN_INTERVAL = 1.0  # 호출 간격(초). 한 채팅에 초당 1건이다
LIMIT = 4000  # 조각 하나의 기준 글자 수. 실제 한도는 4,096자다
AUTH_CODES = (401, 403, 404)  # 틀린 토큰은 401이나 404, 봇이 차단됐으면 403이다
# 틀린 채팅 ID는 400에 이 설명으로 온다(실제 발송으로 확인). 형식 변경이 아니라 설정 오류다
CHAT_NOT_FOUND = "chat not found"
DESCRIPTION_LIMIT = 200  # 원인에 담는 `description`의 최대 글자 수
# 토큰은 `봇 ID:비밀 부분` 모양이다. 비밀 부분만 되돌려 적는 응답에 대비해 따로 가린다.
# 짧은 값까지 가리면 보통 글자가 가려지므로 이 길이 이상일 때만 넣는다
MIN_TOKEN_PART_LENGTH = 8


def _escape(text: str) -> str:
    """HTML 서식에서 뜻이 있는 글자를 바꾼다. `&`부터 바꿔야 두 번 바뀌지 않는다."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


MARKUP = Markup(
    bold=lambda text: f"<b>{text}</b>",
    block=lambda text: f"<pre>{text}</pre>",
    escape_text=_escape,
    escape_table=_escape,
    escape_url=_escape,  # 링크는 태그 없이 주소 그대로 적는다. 글자만 바꾼다
    limit=LIMIT,
)


def _retry_after(response: httpx.Response) -> float | None:
    """429 응답이 알려 준 기다릴 시간(초). `parameters.retry_after`, 없으면 `Retry-After` 헤더다."""
    try:
        payload = response.json()
    except ValueError:
        payload = None  # 텔레그램 앞단이 낸 429는 본문이 JSON이 아닐 수 있다
    parameters = payload.get("parameters") if isinstance(payload, dict) else None
    seconds = parameters.get("retry_after") if isinstance(parameters, dict) else None
    if isinstance(seconds, bool) or not isinstance(seconds, int | float):
        return header_retry_after(response)
    return float(seconds)


class TelegramAdapter:
    """봇으로 채팅 하나에 메시지를 보낸다."""

    name = "telegram"

    def __init__(
        self,
        config: Config,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._token = config.telegram_bot_token
        self._chat_id = config.telegram_chat_id
        token_part = (self._token or "").partition(":")[2]
        if len(token_part) < MIN_TOKEN_PART_LENGTH:
            token_part = ""
        self._caller = HttpCaller(
            self.name,
            MIN_INTERVAL,
            # 토큰이 주소 경로에 들어간다. 오류와 로그에 담기 전에 공용 호출부가 가린다
            secrets=[self._token or "", token_part, self._chat_id or ""],
            # 429는 응답이 알려 준 시간만큼 기다려야 하므로 `send_chunks`가 직접 받는다
            no_retry_statuses=(RATE_LIMITED,),
            transport=transport,
            sleep=sleep,
        )
        self._sleep = sleep

    def available(self) -> bool:
        return bool(self._token and self._chat_id)

    def check(self) -> None:
        """`getMe`를 한 번 부른다. 토큰만 확인된다(채팅 ID는 시험 발송으로 확인한다)."""
        operation = "check"
        if not self._token:
            raise AuthError(self.name, operation, "봇 토큰이 설정되지 않았습니다")
        response = self._call(operation, "GET", CHECK_METHOD)
        if response.status_code == RATE_LIMITED:
            raise TemporaryError(
                self.name,
                operation,
                "HTTP 429: 호출 한도 초과(재시도하지 않음)",
                self._caller.sanitize(response.text),
            )
        result = self._result(operation, response)
        bot_id = result.get("id") if isinstance(result, dict) else None
        if isinstance(bot_id, bool) or not isinstance(bot_id, int):
            raise FormatChangedError(
                self.name,
                operation,
                "응답의 result에 id가 없습니다",
                self._caller.sanitize(response.text),
            )

    def send(self, message: Message) -> None:
        """메시지를 조각으로 나눠 차례로 보낸다. 조각 하나가 실패하면 남은 조각은 보내지 않는다."""
        operation = "send"
        if not self.available():
            raise AuthError(self.name, operation, "봇 토큰 또는 채팅 ID가 설정되지 않았습니다")

        def post(chunk: str) -> httpx.Response:
            body = {
                "chat_id": self._chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            }
            response = self._call(operation, "POST", SEND_METHOD, body)
            # HTTP 429는 `send_chunks`가 기다린 뒤 다시 보낸다. 그 밖의 응답은 여기서 판정한다
            if response.status_code != RATE_LIMITED:
                self._result(operation, response)
            return response

        send_chunks(
            self.name, operation, render(message, MARKUP), post, _retry_after, sleep=self._sleep
        )

    def _call(
        self, operation: str, verb: str, method: str, body: dict[str, Any] | None = None
    ) -> httpx.Response:
        return self._caller.request(operation, verb, f"{HOST}/bot{self._token}/{method}", json=body)

    def _result(self, operation: str, response: httpx.Response) -> Any:
        """본문의 `ok`로 판정해 `result`를 돌려준다. 실패 응답은 어댑터 오류로 바꾼다.

        HTTP 상태가 오류(400 이상)면 본문보다 상태를 먼저 본다. 본문이 `ok: true`여도 성공으로
        보지 않고, 본문을 읽지 못해도 401·403·404는 인증 오류다.
        """
        status = response.status_code
        failed = status >= 400
        raw = self._caller.sanitize(response.text)
        try:
            payload = response.json()
        except ValueError as exc:
            cause = f"응답이 JSON이 아닙니다(HTTP {status})"
            if status in AUTH_CODES:
                raise AuthError(self.name, operation, cause, raw) from exc
            raise FormatChangedError(self.name, operation, cause, raw) from exc
        ok = payload.get("ok") if isinstance(payload, dict) else None
        if not isinstance(ok, bool):
            cause = f"응답에 ok가 없습니다(HTTP {status})"
            if status in AUTH_CODES:
                raise AuthError(self.name, operation, cause, raw)
            raise FormatChangedError(self.name, operation, cause, raw)
        if ok and not failed:
            return payload.get("result")
        code = payload.get("error_code")
        if failed or isinstance(code, bool) or not isinstance(code, int):
            code = status  # 텔레그램은 `error_code`와 같은 HTTP 상태를 준다
        description = payload.get("description")
        if isinstance(description, str) and description:
            # 받은 토큰이나 채팅 ID를 되돌려 적는 응답에 대비해 가린 뒤에 자른다
            detail = self._caller.sanitize(description)[:DESCRIPTION_LIMIT]
        else:
            description = ""
            detail = "설명 없음"
        cause = f"{code}: {detail}"
        if code in AUTH_CODES or (code == 400 and CHAT_NOT_FOUND in description):
            raise AuthError(self.name, operation, cause, raw)
        if code == RATE_LIMITED:
            # HTTP 상태는 429가 아닌데 본문만 한도 초과인 경우다. 기다릴 근거가 없어 실패로 둔다
            raise TemporaryError(self.name, operation, cause, raw)
        raise FormatChangedError(self.name, operation, cause, raw)
