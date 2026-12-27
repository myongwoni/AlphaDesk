"""FRED 어댑터(거시지표, 지표 발표일). 어댑터 명세(DG01) 6.1절의 확인 결과를 따른다."""

import datetime as dt
import json
import math
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import quote, quote_plus

import httpx

from alpha_desk.adapters.http import HttpCaller
from alpha_desk.adapters.releases import dated_events, own_releases
from alpha_desk.config import Config
from alpha_desk.domain import AdapterError, AuthError, Event, FormatChangedError, MacroPoint

HOST = "https://api.stlouisfed.org/fred"
OBSERVATIONS_PATH = "/series/observations"
RELEASE_DATES_PATH = "/release/dates"

MIN_INTERVAL = 0.5  # 호출 간격(초). 한도는 분당 120회다
MISSING_VALUE = "."  # 결측을 뜻하는 값
AUTH_HINT = "api_key"  # 키 오류와 없는 시리즈가 모두 HTTP 400이라 문구로 가른다
CHECK_SERIES = "DFEDTARU"  # 주 7일 행이 있는 미국 기준금리
CHECK_DAYS = 30


def _date(row: dict[str, Any]) -> dt.date:
    value = row.get("date")
    if not isinstance(value, str):
        raise ValueError("date 항목이 없습니다")
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"date 값이 날짜가 아닙니다: {value!r}") from exc


def _point(row: dict[str, Any]) -> MacroPoint | None:
    """관측값 한 행. 결측(`"."`)이면 `None`이다."""
    date = _date(row)
    value = row.get("value")
    if not isinstance(value, str):
        raise ValueError("value 항목이 없습니다")
    if value.strip() == MISSING_VALUE:
        return None
    try:
        number = float(value)
    except ValueError as exc:
        raise ValueError(f"value 값이 숫자가 아닙니다: {value!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"value 값이 숫자가 아닙니다: {value!r}")
    return MacroPoint(date=date, value=number)


class FredAdapter:
    """미국 거시지표의 관측값과 설정된 발표의 예정일."""

    name = "fred"

    def __init__(
        self,
        config: Config,
        *,
        releases: Sequence[Mapping[str, Any]] = (),
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        """`releases`는 설정 `event.releases`의 항목들이다(`key`, `title`, `source_code`).

        `adapter` 항목이 있으면 이 어댑터의 것만 쓰므로 설정값을 통째로 넘겨도 된다.
        """
        self._api_key = config.fred_api_key
        self._releases = own_releases(self.name, releases)
        # 인증키는 주소에 들어간다. 주소에 적힌 모양도 함께 가린다(`dart`와 같다)
        key = self._api_key or ""
        sent = httpx.QueryParams({"api_key": key})
        secrets = [key, quote(key, safe=""), quote_plus(key), str(sent).partition("=")[2]]
        self._caller = HttpCaller(
            self.name, MIN_INTERVAL, secrets=secrets, transport=transport, sleep=sleep
        )
        self._now = now

    def set_releases(self, releases: Sequence[Mapping[str, Any]]) -> None:
        """받을 발표를 바꾼다. 설정 `event.releases`를 그대로 넘기면 자기 몫만 고른다."""
        self._releases = own_releases(self.name, releases)

    def available(self) -> bool:
        return bool(self._api_key)

    def check(self) -> None:
        """미국 기준금리의 최근 30일 관측값을 한 번 부른다. 값이 하나도 없으면 형식 변경이다."""
        operation = "check"
        today = self._now().astimezone(dt.UTC).date()
        start = today - dt.timedelta(days=CHECK_DAYS)
        if not self._observations(operation, CHECK_SERIES, start, today):
            raise FormatChangedError(
                self.name, operation, f"미국 기준금리의 최근 {CHECK_DAYS}일 값이 없습니다"
            )

    def macro_points(self, code: str, start: dt.date, end: dt.date) -> list[MacroPoint]:
        """시리즈의 관측값. 받은 값 그대로이고 결측은 뺀다. 날짜 오름차순이다.

        기간 밖의 행은 버린다. 다만 월간 시리즈는 시작일이 든 달의 1일 행부터 오므로 그 행은
        돌려준다.
        """
        if start > end:
            return []
        return self._observations("macro_points", code, start, end)

    def events(self, start: dt.date, end: dt.date, symbols: list[str] | None = None) -> list[Event]:
        """설정된 발표의 기간 안 예정일. 날짜, `source_id` 오름차순이다.

        FRED는 날짜만 주므로 `note`는 비운다(수집기가 설정의 기본 메모를 채운다).
        `symbols`는 쓰지 않는다.
        """
        operation = "events"
        if start > end:
            return []
        days = []
        for release in self._releases:
            params = {
                "release_id": release.source_code,
                # 이 인자가 없으면 아직 자료가 나오지 않은 앞날의 예정일을 주지 않는다
                "include_release_dates_with_no_data": "true",
                "realtime_start": start.isoformat(),
                "realtime_end": end.isoformat(),
                "sort_order": "asc",
            }
            payload = self._get(operation, RELEASE_DATES_PATH, params)
            for row in self._rows(operation, payload, "release_dates"):
                days.append((release, self._parse(operation, _date, row), None))
        return dated_events(days, start, end)

    # --- 조회 ---

    def _observations(
        self, operation: str, series_id: str, start: dt.date, end: dt.date
    ) -> list[MacroPoint]:
        params = {
            "series_id": series_id,
            "observation_start": start.isoformat(),
            "observation_end": end.isoformat(),
        }
        payload = self._get(operation, OBSERVATIONS_PATH, params)
        # 시리즈의 주기를 알 수 없어, 기간 앞의 행은 월간 값의 날짜(그달 1일)일 때만 받는다
        month_start = start.replace(day=1)
        found: dict[dt.date, MacroPoint] = {}
        for row in self._rows(operation, payload, "observations"):
            point = self._parse(operation, _point, row)
            if point is not None and (start <= point.date <= end or point.date == month_start):
                found.setdefault(point.date, point)
        return sorted(found.values(), key=lambda point: point.date)

    # --- 호출과 오류 판정 ---

    def _get(self, operation: str, path: str, params: dict[str, str]) -> dict[str, Any]:
        """JSON 조회 한 번. HTTP 429와 5xx는 공용 호출부가 재시도한 뒤 일시 오류로 낸다."""
        if not self._api_key:
            raise AuthError(self.name, operation, "인증키가 설정되지 않았습니다")
        response = self._caller.request(
            operation,
            "GET",
            HOST + path,
            params={"api_key": self._api_key, "file_type": "json", **params},
        )
        if response.status_code != 200:
            raise self._failure(operation, response)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise self._format_changed(operation, "응답이 JSON 객체가 아닙니다", response.text)
        return payload

    def _rows(self, operation: str, payload: dict[str, Any], field: str) -> list[Any]:
        rows = payload.get(field)
        if not isinstance(rows, list):
            raise self._format_changed(operation, f"응답에 {field} 목록이 없습니다", payload)
        total = payload.get("count")
        if isinstance(total, int) and not isinstance(total, bool) and total > len(rows):
            # 나머지를 버리면 최근 값이나 뒤쪽 예정일이 빠진 채 저장된다
            raise self._format_changed(
                operation, f"전체 {total}행 가운데 {len(rows)}행만 왔습니다", {"rows": len(rows)}
            )
        return rows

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
        """200이 아닌 응답을 오류로 바꾼다. 문구에 `api_key`가 있으면 인증 오류다."""
        try:
            payload = response.json()
        except ValueError:
            payload = None
        message = payload.get("error_message") if isinstance(payload, dict) else None
        message = message if isinstance(message, str) else ""
        cause = self._caller.sanitize(f"HTTP {response.status_code} {message}".strip())
        is_auth = response.status_code in (401, 403) or (
            response.status_code == 400 and AUTH_HINT in message
        )
        error = AuthError if is_auth else FormatChangedError
        return error(self.name, operation, cause, self._caller.sanitize(response.text))
