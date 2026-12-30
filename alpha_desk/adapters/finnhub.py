"""Finnhub 어댑터(미국 뉴스, 실적 발표일). 어댑터 명세(DG01) 6.1절의 확인 결과를 따른다."""

import datetime as dt
import html
import json
import time
from collections.abc import Callable
from typing import Any

import httpx

from alpha_desk.adapters.http import HttpCaller
from alpha_desk.config import Config
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    Event,
    EventCategory,
    FormatChangedError,
    NewsItem,
    Region,
)

HOST = "https://finnhub.io/api/v1"
NEWS_PATH = "/company-news"
EARNINGS_PATH = "/calendar/earnings"
KEY_HEADER = "X-Finnhub-Token"

MIN_INTERVAL = 1.1  # 호출 간격(초). 한도는 분당 60회다
CHECK_SYMBOL = "AAPL"
# 발표 시점(`hour`)의 메모. 그 밖의 값(대부분 빈 문자열)은 메모를 비운다
HOUR_NOTES = {"bmo": "장 시작 전", "amc": "장 마감 뒤", "dmh": "장중"}


def _text(value: object) -> str:
    """문자 참조를 풀고 공백을 정리한다. 글자가 아니면 빈 문자열이다."""
    return " ".join(html.unescape(value).split()) if isinstance(value, str) else ""


def _present(row: dict[str, Any], field: str) -> object:
    """있어야 하는 항목의 값. 항목이 아예 없으면 `ValueError`다(값이 빈 것은 괜찮다)."""
    if field not in row:
        raise ValueError(f"{field} 항목이 없습니다")
    return row[field]


def _integer(row: dict[str, Any], field: str) -> int:
    value = row.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} 항목이 없거나 정수가 아닙니다: {value!r}")
    return value


def _news_item(row: dict[str, Any]) -> NewsItem | None:
    """기사 한 건. 제목이나 주소가 비었으면 `None`이다."""
    seconds = _integer(row, "datetime")
    try:
        published_at = dt.datetime.fromtimestamp(seconds, dt.UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError(f"datetime 값이 시각이 아닙니다: {seconds!r}") from exc
    title = _text(_present(row, "headline"))
    # 주소는 받은 경유 주소(`https://finnhub.io/api/news?id=…`) 그대로 둔다
    url = _present(row, "url")
    url = url.strip() if isinstance(url, str) else ""
    if not title or not url:
        return None
    return NewsItem(
        title=title,
        url=url,
        publisher=_text(row.get("source")),
        published_at=published_at,
        snippet=_text(row.get("summary")),
    )


def _earnings_event(row: dict[str, Any]) -> Event:
    """실적 일정 한 행. `year`와 `quarter`는 회사의 회계 기준이다."""
    symbol = row.get("symbol")
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol 항목이 없습니다")
    symbol = symbol.strip()
    value = row.get("date")
    if not isinstance(value, str):
        raise ValueError("date 항목이 없습니다")
    try:
        date = dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"date 값이 날짜가 아닙니다: {value!r}") from exc
    year, quarter = _integer(row, "year"), _integer(row, "quarter")
    hour = row.get("hour")
    return Event(
        source_id=f"{symbol}:{year}:{quarter}",
        date=date,
        region=Region.US,
        category=EventCategory.EARNINGS,
        title=f"{symbol} 실적 발표 (FY{year} Q{quarter})",
        symbol=symbol,
        note=HOUR_NOTES.get(hour) if isinstance(hour, str) else None,
    )


class FinnhubAdapter:
    """미국 종목의 뉴스와 실적 발표일."""

    name = "finnhub"

    def __init__(
        self,
        config: Config,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        self._api_key = config.finnhub_api_key
        self._caller = HttpCaller(
            self.name,
            MIN_INTERVAL,
            secrets=[self._api_key or ""],
            transport=transport,
            sleep=sleep,
        )
        self._now = now

    def available(self) -> bool:
        return bool(self._api_key)

    def check(self) -> None:
        """`AAPL`의 오늘(UTC) 하루 뉴스를 한 번 부른다. 기사가 없는 날도 정상이다."""
        today = self._now().astimezone(dt.UTC).date()
        self._news("check", CHECK_SYMBOL, today, today)

    def news(self, query: str, since: dt.datetime) -> list[NewsItem]:
        """종목 코드(`query`)의 `since` 이후(그 시각 포함) 기사. 게시 시각 오름차순이다.

        `since`의 UTC 날짜부터 오늘(UTC)까지를 한 번 부른다. 주소가 같은 기사는 한 번만 준다.
        제목과 주소가 빈 기사는 버린다. 저장할 기사는 수집기가 제목으로 거른다.
        """
        since = since.astimezone(dt.UTC)
        today = self._now().astimezone(dt.UTC).date()
        if since.date() > today:
            return []
        found: dict[str, NewsItem] = {}
        for item in self._news("news", query, since.date(), today):
            if item.published_at >= since:
                found.setdefault(item.url, item)
        return sorted(found.values(), key=lambda item: (item.published_at, item.url))

    def events(self, start: dt.date, end: dt.date, symbols: list[str] | None = None) -> list[Event]:
        """넘겨받은 종목의 기간 안 실적 발표일. 날짜, `source_id` 오름차순이다.

        종목마다 한 번씩 부른다. `symbols`가 없으면 부르지 않는다(전체 일정은 받지 않는다).
        `title`에는 종목 코드가 들어간다. 종목 이름으로 바꾸는 일은 수집기가 한다.
        """
        operation = "events"
        if start > end:
            return []
        codes = dict.fromkeys(code.strip() for code in symbols or [] if code.strip())
        found: dict[str, Event] = {}
        for code in codes:
            params = {"from": start.isoformat(), "to": end.isoformat(), "symbol": code}
            payload = self._get(operation, EARNINGS_PATH, params)
            rows = payload.get("earningsCalendar") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                raise self._format_changed(
                    operation, "응답에 earningsCalendar 목록이 없습니다", payload
                )
            for row in rows:
                event = self._parse(operation, _earnings_event, row)
                # 요청한 종목이 아닌 행은 버린다. 같은 분기가 또 오면 뒤의 것을 쓴다
                if event.symbol == code and start <= event.date <= end:
                    found[event.source_id] = event
        return sorted(found.values(), key=lambda event: (event.date, event.source_id))

    # --- 조회 ---

    def _news(self, operation: str, symbol: str, start: dt.date, end: dt.date) -> list[NewsItem]:
        """기간(UTC 날짜, 양 끝 포함)의 기사를 받은 순서대로 돌려준다."""
        params = {"symbol": symbol, "from": start.isoformat(), "to": end.isoformat()}
        payload = self._get(operation, NEWS_PATH, params)
        if not isinstance(payload, list):
            raise self._format_changed(operation, "응답이 기사 목록이 아닙니다", payload)
        items = (self._parse(operation, _news_item, row) for row in payload)
        return [item for item in items if item is not None]

    # --- 호출과 오류 판정 ---

    def _get(self, operation: str, path: str, params: dict[str, str]) -> Any:
        """JSON 조회 한 번. HTTP 429와 5xx는 공용 호출부가 재시도한 뒤 일시 오류로 낸다."""
        if not self._api_key:
            raise AuthError(self.name, operation, "API 키가 설정되지 않았습니다")
        response = self._caller.request(
            operation, "GET", HOST + path, headers={KEY_HEADER: self._api_key}, params=params
        )
        if response.status_code != 200:
            raise self._failure(operation, response)
        try:
            return response.json()
        except ValueError as exc:
            raise self._format_changed(operation, "응답이 JSON이 아닙니다", response.text) from exc

    def _parse[R](self, operation: str, parse: Callable[[dict[str, Any]], R], row: object) -> R:
        """행을 변환한다. 변환 함수의 `ValueError`는 형식 변경으로 바꾼다."""
        try:
            if not isinstance(row, dict):
                raise ValueError("행이 객체가 아닙니다")
            return parse(row)
        except ValueError as exc:
            raise self._format_changed(operation, str(exc), row) from exc

    def _format_changed(self, operation: str, cause: str, source: object) -> FormatChangedError:
        raw = source if isinstance(source, str) else json.dumps(source, ensure_ascii=False)
        return FormatChangedError(self.name, operation, cause, self._caller.sanitize(raw))

    def _failure(self, operation: str, response: httpx.Response) -> AdapterError:
        """200이 아닌 응답을 오류로 바꾼다. 401과 403은 인증 오류다."""
        try:
            payload = response.json()
        except ValueError:
            payload = None
        message = payload.get("error") if isinstance(payload, dict) else None
        message = message if isinstance(message, str) else ""
        cause = self._caller.sanitize(f"HTTP {response.status_code} {message}".strip())
        error = AuthError if response.status_code in (401, 403) else FormatChangedError
        return error(self.name, operation, cause, self._caller.sanitize(response.text))
