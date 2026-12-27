"""디스코드 웹훅 어댑터(알림 발송). 어댑터 명세(DG01) 6.1절의 "알림 채널"을 따른다.

공식 문서로만 확인했다. 마크다운의 특수문자 처리와 한도 초과 응답은 실제 발송에서 확인한다.
"""

import logging
import re
import time
from collections.abc import Callable
from typing import Any

import httpx

from alpha_desk.adapters.http import HttpCaller
from alpha_desk.adapters.notify import Markup, header_retry_after, render, send_chunks
from alpha_desk.config import Config
from alpha_desk.domain import AuthError, FormatChangedError, Message, TemporaryError

logger = logging.getLogger(__name__)

# `https://discord.com/api/webhooks/{id}/{token}`. 예전 주소(`discordapp.com`)도 받는다
WEBHOOK_URL = re.compile(r"https://(?:discord|discordapp)\.com/api/webhooks/\d+/([A-Za-z0-9_-]+)")
USER_AGENT = "data-collector/0.1"  # 디스코드가 요구한다. 프로젝트 이름과 개인 정보는 넣지 않는다
HEADERS = {"User-Agent": USER_AGENT}

MIN_INTERVAL = 1.0  # 호출 간격(초)
LIMIT = 1900  # 조각 하나의 기준 글자 수. 한도는 2,000자다
SUPPRESS_EMBEDS = 4  # `flags`의 값. 링크 미리보기를 끈다
AUTH_STATUSES = (401, 403, 404)
GONE = 404  # 없는 웹훅. 계속 부르면 디스코드가 차단할 수 있어 다시 부르지 않는다
RATE_LIMITED = 429
CAUSE_LIMIT = 200  # 원인 문구의 최대 글자 수

_MARKDOWN = re.compile(r"([\\*_~`|>#\[\]])")

MARKUP = Markup(
    bold=lambda text: f"**{text}**",
    block=lambda text: f"```\n{text}\n```",
    escape_text=lambda text: _MARKDOWN.sub(r"\\\1", text),
    # 블록 안에서는 `\`가 그대로 보이므로 블록을 끝내는 백틱만 다른 글자로 바꾼다
    escape_table=lambda text: text.replace("`", "'"),
    escape_url=lambda text: text,  # 글처럼 바꾸면 `_`가 든 주소가 깨진다
    limit=LIMIT,
)


def _retry_after(response: httpx.Response) -> float | None:
    """429 응답이 알려 준 기다릴 시간(초). 본문 `retry_after`, 없으면 `Retry-After` 헤더다."""
    try:
        payload = response.json()
    except ValueError:
        payload = None  # 디스코드 앞단(Cloudflare)의 429는 본문이 JSON이 아니다
    if isinstance(payload, dict):
        wait = payload.get("retry_after")
        if isinstance(wait, int | float) and not isinstance(wait, bool):
            return float(wait)
    return header_retry_after(response)


def webhook_token(url: str | None) -> str | None:
    """웹훅 주소의 토큰 부분. 주소가 없거나 웹훅 주소 모양이 아니면 `None`이다.

    설정됐는지의 판정은 이 함수 하나로 한다(어댑터와 관리 화면이 함께 쓴다).
    """
    matched = WEBHOOK_URL.fullmatch(url or "")
    return matched.group(1) if matched else None


class DiscordAdapter:
    """웹훅 하나로 메시지를 보낸다. 웹훅 주소 전체가 비밀값이다."""

    name = "discord"

    def __init__(
        self,
        config: Config,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        url = config.discord_webhook_url or ""
        token = webhook_token(url)
        if url and token is None:
            # 주소는 적지 않는다. 잘못 적은 주소에도 토큰이 들어 있을 수 있다
            logger.warning(
                "%s: DISCORD_WEBHOOK_URL이 웹훅 주소 모양이 아니라 미설정으로 봅니다", self.name
            )
        self._url = url if token else None
        self._caller = HttpCaller(
            self.name,
            MIN_INTERVAL,
            # 모양이 틀린 주소도 가린다. 점검 응답에는 `token`이 들어 있다
            secrets=[url, token or ""],
            # 기다릴 시간을 응답이 알려 주므로 공용 호출부의 재시도 대신 `send_chunks`가 기다린다
            no_retry_statuses=(RATE_LIMITED,),
            transport=transport,
            sleep=sleep,
        )
        self._sleep = sleep
        self._gone = False  # 404를 받았는지. 프로세스가 끝날 때까지 유지한다

    def available(self) -> bool:
        return self._url is not None

    def check(self) -> None:
        """웹훅 주소를 GET해 웹훅 정보를 받는다. 메시지를 보내지 않는다."""
        operation = "check"
        response = self._request(operation, "GET")
        if response.status_code == RATE_LIMITED:
            raise TemporaryError(
                self.name, operation, "HTTP 429: 호출 한도 초과", self._raw(response)
            )
        self._judge(operation, response)

    def send(self, message: Message) -> None:
        """메시지를 조각으로 나눠 차례로 보낸다. 조각 하나라도 실패하면 예외를 낸다."""
        operation = "send"

        def post(chunk: str) -> httpx.Response:
            body = {
                "content": chunk,
                "flags": SUPPRESS_EMBEDS,
                "allowed_mentions": {"parse": []},  # `@everyone` 등 모든 멘션을 막는다
            }
            # `wait=true`여야 204가 아니라 200과 메시지 객체가 온다
            response = self._request(operation, "POST", params={"wait": "true"}, json=body)
            if response.status_code != RATE_LIMITED:
                self._judge(operation, response)
            return response

        send_chunks(
            self.name, operation, render(message, MARKUP), post, _retry_after, sleep=self._sleep
        )

    def _request(
        self,
        operation: str,
        method: str,
        *,
        params: dict[str, str] | None = None,
        json: Any = None,
    ) -> httpx.Response:
        if self._url is None:
            raise AuthError(self.name, operation, "웹훅 주소가 설정되지 않았습니다")
        if self._gone:
            raise AuthError(self.name, operation, "HTTP 404를 받은 웹훅이라 호출하지 않음")
        return self._caller.request(
            operation, method, self._url, headers=HEADERS, params=params, json=json
        )

    def _judge(self, operation: str, response: httpx.Response) -> None:
        """429가 아닌 응답을 판정한다. 성공은 200과 본문의 `id`다."""
        status = response.status_code
        raw = self._raw(response)
        if status == GONE:
            self._gone = True
        if status in AUTH_STATUSES:
            raise AuthError(self.name, operation, self._cause(response), raw)
        if status != 200:
            raise FormatChangedError(self.name, operation, self._cause(response), raw)
        try:
            payload = response.json()
        except ValueError as exc:
            raise FormatChangedError(self.name, operation, "응답이 JSON이 아닙니다", raw) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
            raise FormatChangedError(self.name, operation, "응답에 id가 없습니다", raw)

    def _cause(self, response: httpx.Response) -> str:
        """실패 응답의 원인. 본문이 JSON이면 `code`와 `message`를 붙인다.

        `HTTP 400 · 50035: Invalid Form Body` 모양이다. 비밀값을 가린 뒤에 자른다.
        """
        cause = f"HTTP {response.status_code}"
        try:
            payload = response.json()
        except ValueError:
            return cause
        if not isinstance(payload, dict):
            return cause
        code, message = payload.get("code"), payload.get("message")
        parts = []
        if isinstance(code, int) and not isinstance(code, bool):
            parts.append(str(code))
        if isinstance(message, str) and message:
            parts.append(message)
        if not parts:
            return cause
        detail = self._caller.sanitize(" ".join(": ".join(parts).split()))
        return f"{cause} · {detail}"[:CAUSE_LIMIT]

    def _raw(self, response: httpx.Response) -> str:
        return self._caller.sanitize(response.text)
