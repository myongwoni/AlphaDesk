"""한국은행 ECOS 어댑터(거시지표). 어댑터 명세(DG01) 6.1절의 확인 결과를 따른다."""

import datetime as dt
import json
import logging
import math
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

from alpha_desk.adapters.http import HttpCaller
from alpha_desk.config import Config
from alpha_desk.domain import (
    AdapterError,
    AuthError,
    FormatChangedError,
    MacroPoint,
    NotSupportedError,
)

logger = logging.getLogger(__name__)

HOST = "https://ecos.bok.or.kr/api"
SERVICE = "StatisticSearch"
MIN_INTERVAL = 0.3  # 호출 간격(초)
KST = dt.timezone(dt.timedelta(hours=9))
FIRST_ROW = 1
LAST_ROW = 100_000  # 한 번에 받을 수 있는 최대 행 수. 5년 치 일별 값은 2,000행이 안 된다
CHECK_CODE = "722Y001/D/0101000"  # 기준금리. 주말에도 행이 있다
CHECK_DAYS = 30  # 긴 연휴 뒤에도 비지 않게 넉넉히 잡는다

DAILY = "D"
# 주기마다 요청 날짜와 응답 `TIME`의 형식. 월별 값은 그달 1일로 둔다
TIME_FORMATS: dict[str, str] = {DAILY: "%Y%m%d", "M": "%Y%m"}

CODE_AUTH = "INFO-100"
CODE_NO_DATA = "INFO-200"  # 틀린 통계표·항목·주기에도 같은 값이 온다
# 제공자 문서의 코드 설명을 따른다: 조회 시간 초과, 서버 오류, DB 연결·조회 오류, 과도한 호출
TEMPORARY_CODES = ("ERROR-400", "ERROR-500", "ERROR-600", "ERROR-601", "ERROR-602")


def _payload(response: httpx.Response) -> dict[str, Any] | None:
    """본문의 JSON 객체. 읽을 수 없으면 `None`이다."""
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _result(payload: dict[str, Any] | None) -> tuple[str, str] | None:
    """본문의 `RESULT.CODE`와 `RESULT.MESSAGE`. 없으면 `None`이다."""
    result = payload.get("RESULT") if payload else None
    if not isinstance(result, dict) or not isinstance(result.get("CODE"), str):
        return None
    return result["CODE"].strip(), str(result.get("MESSAGE", ""))


def _is_temporary(response: httpx.Response) -> bool:
    """HTTP 200으로 오는 일시 오류인지. 공용 호출부가 재시도하게 알려 준다."""
    result = _result(_payload(response))
    return result is not None and result[0] in TEMPORARY_CODES


def _point(row: dict[str, Any], time_format: str) -> MacroPoint | None:
    """행 하나의 날짜와 값. 값이 비었거나 숫자가 아니면 `None`이다.

    날짜를 읽을 수 없으면 `ValueError`를 낸다.
    """
    time_text = row.get("TIME")
    if not isinstance(time_text, str):
        raise ValueError("TIME 항목이 없습니다")
    text = time_text.strip()
    try:
        # 월별(`YYYYMM`)은 일이 없어 1일로 읽힌다
        date = dt.datetime.strptime(text, time_format).date()
    except ValueError as exc:
        raise ValueError(f"TIME 값이 날짜가 아닙니다: {time_text!r}") from exc
    # `strptime`은 자릿수가 모자라도 읽는다(`202612`를 2026-01-02로). 다시 적어 같은지 본다
    if f"{date:{time_format}}" != text:
        raise ValueError(f"TIME 값이 주기와 다른 형식입니다: {time_text!r}")
    value_text = row.get("DATA_VALUE")
    if not isinstance(value_text, str):
        return None
    try:
        value = float(value_text.strip().replace(",", ""))
    except ValueError:
        return None
    return MacroPoint(date=date, value=value) if math.isfinite(value) else None


class EcosAdapter:
    """한국 거시지표(기준금리, 국고채 금리, 환율)의 일별·월별 값."""

    name = "ecos"

    def __init__(
        self,
        config: Config,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        self._api_key = config.ecos_api_key
        # 인증키는 주소의 경로에 들어간다. 경로에 적힌 모양(퍼센트 인코딩)도 함께 가린다
        key = self._api_key or ""
        self._caller = HttpCaller(
            self.name,
            MIN_INTERVAL,
            secrets=[key, quote(key, safe="")],
            transport=transport,
            sleep=sleep,
        )
        self._now = now

    def available(self) -> bool:
        return bool(self._api_key)

    def check(self) -> None:
        """기준금리의 최근 30일 값을 한 번 받는다. 값이 하나도 없으면 형식 변경으로 본다."""
        operation = "check"
        today = self._now().astimezone(KST).date()
        points = self._points(operation, CHECK_CODE, today - dt.timedelta(days=CHECK_DAYS), today)
        if not points:
            raise FormatChangedError(
                self.name, operation, f"기준금리의 최근 {CHECK_DAYS}일 값이 없습니다"
            )

    def macro_points(self, code: str, start: dt.date, end: dt.date) -> list[MacroPoint]:
        """`통계표/주기/항목`의 시작일부터 종료일까지 값. 날짜 오름차순이다.

        일별 지표는 기간 밖의 행을 버린다.
        월별 지표는 시작일과 종료일이 속한 달을 모두 포함하고, 날짜는 그달 1일이다.
        """
        return self._points("macro_points", code, start, end)

    def _points(self, operation: str, code: str, start: dt.date, end: dt.date) -> list[MacroPoint]:
        table, cycle, item = self._split(operation, code)
        if start > end:
            return []
        time_format = TIME_FORMATS[cycle]
        segments = (
            SERVICE,
            self._require_key(operation),
            "json",
            "kr",
            str(FIRST_ROW),
            str(LAST_ROW),
            table,
            cycle,
            f"{start:{time_format}}",
            f"{end:{time_format}}",
            item,
        )
        path = "/".join(quote(segment, safe="") for segment in segments)
        response = self._caller.request(
            operation, "GET", f"{HOST}/{path}", is_temporary=_is_temporary
        )
        found: dict[dt.date, MacroPoint] = {}
        for row in self._rows(operation, response):
            if not isinstance(row, dict):
                raise self._format_changed(operation, "행이 객체가 아닙니다", row)
            # 항목을 빼고 부르면 통계표의 모든 항목이 섞여 온다. 다른 항목의 값을 저장하지 않게 한다
            if row.get("STAT_CODE") != table or row.get("ITEM_CODE1") != item:
                raise self._format_changed(
                    operation, f"요청({table}, {item})과 다른 항목이 왔습니다", row
                )
            try:
                point = _point(row, time_format)
            except ValueError as exc:
                raise self._format_changed(operation, str(exc), row) from exc
            # 일별은 기간 밖의 행을 버린다. 월별은 시작일이 든 달의 1일 행을 그대로 돌려준다
            if point is not None and (cycle != DAILY or start <= point.date <= end):
                found[point.date] = point
        return sorted(found.values(), key=lambda point: point.date)

    def _split(self, operation: str, code: str) -> tuple[str, str, str]:
        """`통계표/주기/항목`을 나눈다. 모양이 다르거나 지원하지 않는 주기면 오류다."""
        parts = [part.strip() for part in code.split("/")]
        if len(parts) != 3 or not all(parts) or any(" " in part for part in parts):
            raise NotSupportedError(
                self.name, operation, f"코드는 `통계표/주기/항목` 모양이어야 합니다: {code!r}"
            )
        table, cycle, item = parts
        if cycle not in TIME_FORMATS:
            supported = ", ".join(TIME_FORMATS)
            raise NotSupportedError(
                self.name, operation, f"지원하지 않는 주기({supported}만 지원): {code!r}"
            )
        return table, cycle, item

    def _require_key(self, operation: str) -> str:
        if not self._api_key:
            raise AuthError(self.name, operation, "인증키가 설정되지 않았습니다")
        return self._api_key

    # --- 응답과 오류 판정 ---

    def _rows(self, operation: str, response: httpx.Response) -> list[Any]:
        """응답의 행 목록. 자료 없음(`INFO-200`)이면 빈 목록이다."""
        payload = _payload(response)
        if payload is None or SERVICE not in payload:
            result = _result(payload)
            if result is not None and result[0] == CODE_NO_DATA:
                return []
            raise self._failure(operation, response, result)
        body = payload[SERVICE]
        rows = body.get("row") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise self._format_changed(operation, f"응답에 {SERVICE}.row 목록이 없습니다", payload)
        total = body.get("list_total_count")
        if isinstance(total, int) and total > len(rows):
            # 나머지를 버리면 최근 값이 빠진 채 저장된다
            raise self._format_changed(
                operation, f"전체 {total}행 가운데 {len(rows)}행만 왔습니다", {"rows": len(rows)}
            )
        return rows

    def _format_changed(self, operation: str, cause: str, source: object) -> FormatChangedError:
        raw = source if isinstance(source, str) else json.dumps(source, ensure_ascii=False)
        return FormatChangedError(self.name, operation, cause, self._caller.sanitize(raw))

    def _failure(
        self, operation: str, response: httpx.Response, result: tuple[str, str] | None
    ) -> AdapterError:
        """정상도 자료 없음도 아닌 응답을 오류로 바꾼다. 일시 오류는 공용 호출부가 거른다."""
        raw = self._caller.sanitize(response.text)
        if result is None:
            cause = f"응답에 {SERVICE}도 RESULT도 없습니다(HTTP {response.status_code})"
            error = AuthError if response.status_code in (401, 403) else FormatChangedError
            return error(self.name, operation, cause, raw)
        cause = self._caller.sanitize(f"RESULT.CODE={result[0]} {result[1]}")
        error = AuthError if result[0] == CODE_AUTH else FormatChangedError
        return error(self.name, operation, cause, raw)
