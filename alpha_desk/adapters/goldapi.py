"""gold-api 어댑터(금 현물). 어댑터 명세(DG01) 6.1절의 확인 결과를 따른다."""

import datetime as dt
import math
import time
from collections.abc import Callable
from typing import Any

import httpx

from alpha_desk.adapters.http import HttpCaller
from alpha_desk.config import Config
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    FormatChangedError,
    MacroPoint,
    TemporaryError,
)

HOST = "https://api.gold-api.com"
HISTORY_PATH = "/history"
PRICE_PATH = "/price/{symbol}"
KEY_HEADER = "x-api-key"

MIN_INTERVAL = 1.0  # 호출 간격(초). 무료 한도는 시간당 10회라 간격으로는 지킬 수 없다
CHECK_SYMBOL = "XAU"
DAY_FORMAT = "%Y-%m-%d %H:%M:%S"  # `2026-12-23 00:00:00`. UTC 하루의 시작이다
ONE_DAY = dt.timedelta(days=1)
SATURDAY = 5  # `weekday()`가 이 값 이상이면 주말이다
AUTH_STATUSES = (401, 403)
RATE_LIMITED = 429


def _date(row: Any) -> dt.date:
    """행의 날짜. 형식이 다르면 `ValueError`를 낸다."""
    if not isinstance(row, dict):
        raise ValueError("행이 객체가 아닙니다")
    day = row.get("day")
    if not isinstance(day, str):
        raise ValueError("day 항목이 없습니다")
    try:
        return dt.datetime.strptime(day, DAY_FORMAT).date()
    except ValueError as exc:
        raise ValueError(f"day 값을 날짜로 읽을 수 없습니다: {day!r}") from exc


def _value(row: dict[str, Any]) -> float:
    """행의 평균가. 형식이 다르면 `ValueError`를 낸다."""
    price = row.get("avg_price")
    if not isinstance(price, str):
        raise ValueError("avg_price 항목이 없습니다")
    try:
        value = float(price)
    except ValueError as exc:
        raise ValueError(f"avg_price 값을 숫자로 읽을 수 없습니다: {price!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"avg_price 값이 가격이 아닙니다: {price!r}")
    return value


def _timestamp(date: dt.date) -> int:
    """그날 0시(UTC)의 유닉스 초."""
    return int(dt.datetime.combine(date, dt.time(), tzinfo=dt.UTC).timestamp())


class GoldApiAdapter:
    """금 현물의 일별 평균가. 종가는 주지 않는다."""

    name = "goldapi"

    def __init__(
        self,
        config: Config,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        self._api_key = config.goldapi_api_key
        self._caller = HttpCaller(
            self.name,
            MIN_INTERVAL,
            secrets=[self._api_key or ""],
            # 시간당 10회뿐인 한도를 재시도로 더 쓰지 않는다
            no_retry_statuses=(RATE_LIMITED,),
            transport=transport,
            sleep=sleep,
        )
        self._now = now

    def available(self) -> bool:
        return bool(self._api_key)

    def check(self) -> None:
        """키가 필요 없는 현재가(`/price/XAU`)를 한 번 부른다. 과거 조회의 한도를 쓰지 않는다."""
        operation = "check"
        payload = self._get(operation, PRICE_PATH.format(symbol=CHECK_SYMBOL))
        if not isinstance(payload, dict):
            raise self._format_changed(operation, "응답이 객체가 아닙니다", payload)
        price = payload.get("price")
        if isinstance(price, bool) or not isinstance(price, int | float) or price <= 0:
            raise self._format_changed(operation, "응답에 price가 없습니다", payload)
        if payload.get("symbol") != CHECK_SYMBOL:
            raise self._format_changed(operation, f"{CHECK_SYMBOL}가 아닌 응답입니다", payload)

    def macro_points(self, code: str, start: dt.date, end: dt.date) -> list[MacroPoint]:
        """일별 평균가. 코드는 gold-api의 기호(`XAU`)이고 날짜는 UTC 하루다. 요청은 한 번이다.

        주말 행, 아직 끝나지 않은 오늘(UTC) 행, 기간 밖의 행은 버린다. 버리는 행의 값은 보지
        않는다(쓰지 않을 행 하나 때문에 전체가 실패하지 않게 한다).
        """
        operation = "macro_points"
        if not self._api_key:
            raise AuthError(self.name, operation, "API 키가 설정되지 않았습니다")
        if start > end:
            return []
        params = {
            "symbol": code,
            "startTimestamp": str(_timestamp(start)),
            "endTimestamp": str(_timestamp(end + ONE_DAY) - 1),  # 종료일의 마지막 초
            "groupBy": "day",
            "aggregation": "avg",
            "orderBy": "asc",
        }
        payload = self._get(operation, HISTORY_PATH, params, {KEY_HEADER: self._api_key})
        if not isinstance(payload, list):
            raise self._format_changed(operation, "응답이 목록이 아닙니다", payload)
        today = self._now().astimezone(dt.UTC).date()
        found: dict[dt.date, MacroPoint] = {}
        for row in payload:
            try:
                date = _date(row)
                if date.weekday() >= SATURDAY or date >= today or not start <= date <= end:
                    continue
                found[date] = MacroPoint(date=date, value=_value(row))
            except ValueError as exc:
                raise self._format_changed(operation, str(exc), row) from exc
        return [found[date] for date in sorted(found)]

    def _get(
        self,
        operation: str,
        path: str,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """한 번 부르고 본문(JSON)을 돌려준다. 오류 응답은 어댑터 오류로 바꾼다."""
        response = self._caller.request(
            operation, "GET", f"{HOST}{path}", params=params, headers=headers
        )
        status = response.status_code
        raw = self._caller.sanitize(response.text)
        if status == RATE_LIMITED:
            raise TemporaryError(
                self.name, operation, "HTTP 429: 호출 한도 초과(재시도하지 않음)", raw
            )
        if status in AUTH_STATUSES:
            raise AuthError(self.name, operation, f"HTTP {status}", raw)
        if status != 200:
            raise FormatChangedError(self.name, operation, f"HTTP {status}", raw)
        try:
            return response.json()
        except ValueError as exc:
            raise FormatChangedError(self.name, operation, "응답이 JSON이 아닙니다", raw) from exc

    def _format_changed(self, operation: str, cause: str, raw: Any) -> AdapterError:
        return FormatChangedError(self.name, operation, cause, self._caller.sanitize(repr(raw)))
