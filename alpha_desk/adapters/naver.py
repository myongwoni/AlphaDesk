"""네이버 어댑터(뉴스 검색, NAVER API HUB). 어댑터 명세(DG01) 6.1절의 확인 결과를 따른다."""

import datetime as dt
import html
import json
import logging
import re
import time
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from alpha_desk.adapters.http import HttpCaller
from alpha_desk.config import Config
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    FormatChangedError,
    NewsItem,
    TemporaryError,
)

logger = logging.getLogger(__name__)

URL = "https://naverapihub.apigw.ntruss.com/search/v1/news"
ID_HEADER = "X-NCP-APIGW-API-KEY-ID"
SECRET_HEADER = "X-NCP-APIGW-API-KEY"

MIN_INTERVAL = 0.2  # 호출 간격(초)
PAGE_SIZE = 100  # `display`의 최댓값
# 한 번에 받는 쪽 수의 상한. `start`는 1000까지다. 삼성전자는 500건이 9시간 치였다
MAX_PAGES = 10
RATE_LIMITED = 429  # 하루 한도 초과. 다시 불러도 풀리지 않는다
SYSTEM_ERROR = "SE99"  # 검색 서버의 일시 오류
CHECK_QUERY = "삼성전자"

_TAG = re.compile(r"</?[A-Za-z][^>]*>")


def _clean(text: str) -> str:
    """태그를 지우고 문자 참조를 풀고 공백을 정리한다."""
    return " ".join(html.unescape(_TAG.sub("", text)).split())


def _error_code(response: httpx.Response) -> tuple[str, str]:
    """오류 본문의 코드와 문구. 관문과 검색의 두 가지 모양을 모두 읽는다."""
    try:
        payload = response.json()
    except ValueError:
        return "", ""
    if not isinstance(payload, dict):
        return "", ""
    gateway = payload.get("error")
    if isinstance(gateway, dict):
        code, message = gateway.get("errorCode"), gateway.get("message")
    else:
        code, message = payload.get("errorCode"), payload.get("errorMessage")
    return (
        code if isinstance(code, str) else "",
        message if isinstance(message, str) else "",
    )


def _is_system_error(response: httpx.Response) -> bool:
    return _error_code(response)[0] == SYSTEM_ERROR


def _item(row: dict[str, Any]) -> tuple[dt.datetime, NewsItem | None]:
    """기사 한 건의 게시 시각(UTC)과 기사. 쓸 수 있는 주소가 없으면 기사는 `None`이다."""
    title, published = row.get("title"), row.get("pubDate")
    if not isinstance(title, str):
        raise ValueError("title 항목이 없습니다")
    if not isinstance(published, str):
        raise ValueError("pubDate 항목이 없습니다")
    try:
        published_at = parsedate_to_datetime(published)
    except ValueError as exc:
        raise ValueError(f"pubDate 값이 시각이 아닙니다: {published!r}") from exc
    if published_at.tzinfo is None:
        raise ValueError(f"pubDate 값에 시간대가 없습니다: {published!r}")
    published_at = published_at.astimezone(dt.UTC)
    for field in ("originallink", "link"):
        value = row.get(field)
        url = value.strip() if isinstance(value, str) else ""
        try:
            host = urlsplit(url).hostname
        except ValueError:  # 대괄호가 어긋난 주소 등
            host = None
        if host:
            break
    else:
        return published_at, None
    description = row.get("description")
    item = NewsItem(
        title=_clean(title),
        url=url,
        publisher=host.removeprefix("www."),
        published_at=published_at,
        snippet=_clean(description) if isinstance(description, str) else "",
    )
    return published_at, item


class NaverAdapter:
    """국내 뉴스 검색. 검색어는 종목 이름이다."""

    name = "naver"

    def __init__(
        self,
        config: Config,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client_id = config.naver_client_id
        self._client_secret = config.naver_client_secret
        self.truncated = False  # 마지막 `news()`가 쪽 수 상한에서 멈춰 더 있을 수 있는지
        self._caller = HttpCaller(
            self.name,
            MIN_INTERVAL,
            secrets=[self._client_id or "", self._client_secret or ""],
            no_retry_statuses=(RATE_LIMITED,),
            transport=transport,
            sleep=sleep,
        )

    def available(self) -> bool:
        return bool(self._client_id and self._client_secret)

    def check(self) -> None:
        """`삼성전자`를 한 건만 검색한다. 기사가 없으면 형식 변경이다."""
        operation = "check"
        if not self._page(operation, CHECK_QUERY, start=1, display=1):
            raise FormatChangedError(self.name, operation, f"{CHECK_QUERY} 검색 결과가 없습니다")

    def news(self, query: str, since: dt.datetime) -> list[NewsItem]:
        """`since` 이후(같은 시각 포함)의 기사. 게시 시각 오름차순이고 주소 중복이 없다.

        최신순으로 100건씩 받는다. 쪽의 가장 오래된 기사가 `since`보다 앞서거나, 쪽이 100건
        미만이거나, 10쪽을 받으면 멈춘다. 10쪽에서 멈췄는데 `since`까지 닿지 못했으면(더 있을 수
        있음) 경고를 남기고 `truncated`를 참으로 둔다. 뉴스 수집이 이를 수집 이력에 적는다.
        """
        if since.tzinfo is None:
            raise ValueError("since는 시간대가 붙은 시각이어야 합니다")
        self.truncated = False
        found: dict[str, NewsItem] = {}
        for page in range(MAX_PAGES):
            rows = self._page("news", query, start=page * PAGE_SIZE + 1, display=PAGE_SIZE)
            for _published_at, item in rows:
                if item is not None and item.published_at >= since:
                    found.setdefault(item.url, item)
            # 주소가 없어 버린 기사의 시각도 멈춤 판정에는 쓴다
            if len(rows) < PAGE_SIZE or min(published_at for published_at, _ in rows) < since:
                break
        else:
            self.truncated = True
            logger.warning(
                "%s news: %d쪽에서 멈췄습니다. 더 오래된 기사가 있을 수 있습니다(%s)",
                self.name,
                MAX_PAGES,
                query,
            )
        return sorted(found.values(), key=lambda item: (item.published_at, item.url))

    # --- 호출과 오류 판정 ---

    def _page(
        self, operation: str, query: str, *, start: int, display: int
    ) -> list[tuple[dt.datetime, NewsItem | None]]:
        """검색 한 쪽. 행마다 (게시 시각, 기사)이고 주소가 없는 기사는 `None`이다."""
        if not (self._client_id and self._client_secret):
            raise AuthError(self.name, operation, "클라이언트 ID나 시크릿이 설정되지 않았습니다")
        response = self._caller.request(
            operation,
            "GET",
            URL,
            headers={ID_HEADER: self._client_id, SECRET_HEADER: self._client_secret},
            params={"query": query, "display": display, "start": start, "sort": "date"},
            is_temporary=_is_system_error,
        )
        if response.status_code != 200:
            raise self._failure(operation, response)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise self._format_changed(operation, "응답이 JSON 객체가 아닙니다", response.text)
        rows = payload.get("items")
        if not isinstance(rows, list):
            raise self._format_changed(operation, "응답에 items 목록이 없습니다", payload)
        result: list[tuple[dt.datetime, NewsItem | None]] = []
        for row in rows:
            try:
                if not isinstance(row, dict):
                    raise ValueError("기사가 객체가 아닙니다")
                result.append(_item(row))
            except ValueError as exc:
                raise self._format_changed(operation, str(exc), row) from exc
        return result

    def _format_changed(self, operation: str, cause: str, source: object) -> FormatChangedError:
        raw = source if isinstance(source, str) else json.dumps(source, ensure_ascii=False)
        return FormatChangedError(self.name, operation, cause, self._caller.sanitize(raw))

    def _failure(self, operation: str, response: httpx.Response) -> AdapterError:
        """200이 아닌 응답을 오류로 바꾼다."""
        status = response.status_code
        code, message = _error_code(response)
        raw = self._caller.sanitize(response.text)
        if status == RATE_LIMITED:
            cause = f"HTTP {status}: 하루 호출 한도 초과(재시도하지 않음)"
            return TemporaryError(self.name, operation, cause, raw)
        parts = (f"HTTP {status}", code, message)
        cause = self._caller.sanitize(" ".join(part for part in parts if part))
        error = AuthError if status in (401, 403) else FormatChangedError
        return error(self.name, operation, cause, raw)
