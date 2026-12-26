"""yfinance 어댑터(미국 일봉). 어댑터 명세(DG01) 6.1절의 확인 결과를 따른다."""

import datetime as dt
import json
import logging
import math
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pandas as pd
import yfinance as yf
from yfinance.exceptions import (
    YFDataException,
    YFException,
    YFRateLimitError,
    YFTickerMissingError,
)

from alpha_desk.adapters.http import RETRY_DELAYS
from alpha_desk.config import Config
from alpha_desk.domain import (
    DailyBar,
    FormatChangedError,
    Market,
    NotSupportedError,
    SymbolKind,
    TemporaryError,
)

logger = logging.getLogger(__name__)

# 실행한 폴더와 관계없이 프로젝트 루트(이 패키지의 위) 아래에 둔다
CACHE_DIR = Path(__file__).resolve().parents[2] / ".tmp" / "yfinance-cache"
MIN_INTERVAL = 1.0  # 호출 간격(초)
CHECK_CODE = "SPY"
CHECK_DAYS = 5
ONE_DAY = dt.timedelta(days=1)
PRICE_COLUMNS = ("Open", "High", "Low", "Close")
REQUIRED_COLUMNS = (*PRICE_COLUMNS, "Volume")
RAW_ROWS = 5  # 오류에 담는 원본 표의 행 수

# 코드, 시작일, 종료일(포함)을 받아 yfinance의 일봉 표를 돌려주는 함수
Fetch = Callable[[str, dt.date, dt.date], pd.DataFrame]

# 일시 장애로 보고 재시도하는 예외. 네트워크 오류와 시간 초과는 `OSError`로 온다
# (curl_cffi의 `RequestException`이 `OSError`의 자식이다). JSON이 아닌 응답은 서버 오류 화면이다
_TEMPORARY = (OSError, YFRateLimitError, YFDataException, json.JSONDecodeError)
# 응답 구조가 달라졌을 때 yfinance 안에서 그대로 새어 나오는 예외
_UNEXPECTED = (KeyError, IndexError, TypeError, AttributeError, ValueError)

_setup_lock = threading.Lock()
_setup_done = False


def _setup_yfinance() -> None:
    """첫 호출 전에 한 번만 캐시 위치를 프로젝트 안으로 돌리고 실패를 예외로 받게 한다."""
    global _setup_done
    with _setup_lock:
        if _setup_done:
            return
        yf.set_tz_cache_location(str(CACHE_DIR))
        # 기본 설정은 실패해도 빈 표를 줘서 "자료 없음"과 구분할 수 없다
        yf.config.debug.hide_exceptions = False
        _setup_done = True


def fetch_history(code: str, start: dt.date, end: dt.date) -> pd.DataFrame:
    """실제 yfinance를 부르는 기본 함수."""
    _setup_yfinance()
    # yfinance의 `end`는 결과에 포함되지 않는다(2026-12-26 실제 호출로 확인). 하루 뒤를 넘긴다
    return yf.Ticker(code).history(
        start=start.isoformat(),
        end=(end + ONE_DAY).isoformat(),
        interval="1d",
        auto_adjust=False,  # 기본값은 배당까지 반영해 수정주가 기준과 어긋난다
    )


def _number(value: object, column: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{column} 값이 숫자가 아닙니다: {value!r}")
    return float(value)


def _bar(stamp: object, row: dict[str, object]) -> DailyBar:
    """행 하나를 바꾼다. 형식이 다르면 `ValueError`를 낸다."""
    if not isinstance(stamp, pd.Timestamp):
        raise ValueError(f"날짜가 아닙니다: {stamp!r}")
    volume = _number(row["Volume"], "Volume")
    if not volume.is_integer():
        raise ValueError(f"Volume 값이 정수가 아닙니다: {volume!r}")
    # 부동소수 잡음이 있어 소수 4자리로 반올림한다. 거래대금은 주지 않는다
    prices = {name.lower(): round(_number(row[name], name), 4) for name in PRICE_COLUMNS}
    # 시간대가 붙은 시각에서 날짜만 떼면 그 거래소의 현지 날짜다
    return DailyBar(date=stamp.date(), volume=int(volume), **prices)


class YahooAdapter:
    """일봉(미국 종목·ETF·지수). 거시지표는 M4에서 더한다. 키가 필요 없다."""

    name = "yahoo"

    def __init__(
        self,
        config: Config,  # 읽는 설정이 없다. 등록 표의 다른 어댑터와 만드는 방법을 맞춘다
        *,
        fetch: Fetch = fetch_history,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        self._fetch = fetch
        self._sleep = sleep
        self._clock = clock
        self._now = now
        self._lock = threading.Lock()
        self._next_at = float("-inf")  # 다음 호출을 시작해도 되는 시각

    def available(self) -> bool:
        return True

    def check(self) -> None:
        """`SPY`의 최근 5일을 부른다."""
        today = self._now().date()
        bars = self._bars("check", CHECK_CODE, today - dt.timedelta(days=CHECK_DAYS), today)
        if not bars:
            raise FormatChangedError(self.name, "check", f"{CHECK_CODE}의 일봉이 비어 있습니다")

    def daily_bars(
        self, market: Market, kind: SymbolKind, code: str, start: dt.date, end: dt.date
    ) -> list[DailyBar]:
        """일봉. 코드는 yahoo 코드다(종목은 티커, 지수는 `^GSPC` 등)."""
        if market != Market.US:
            raise NotSupportedError(self.name, "daily_bars", f"지원하지 않는 대상: {market} {kind}")
        return self._bars("daily_bars", code, start, end)

    def _bars(self, operation: str, code: str, start: dt.date, end: dt.date) -> list[DailyBar]:
        if start > end:
            return []
        table = self._call(operation, code, start, end)
        if table is None or table.empty:
            return []
        raw = table.head(RAW_ROWS).to_csv()
        missing = [name for name in REQUIRED_COLUMNS if name not in table.columns]
        if missing:
            raise FormatChangedError(
                self.name, operation, f"응답에 {', '.join(missing)} 열이 없습니다", raw
            )
        found: dict[dt.date, DailyBar] = {}
        rows = table[list(REQUIRED_COLUMNS)].to_dict("records")
        for stamp, row in zip(table.index, rows, strict=True):
            try:
                bar = _bar(stamp, row)
            except ValueError as exc:
                raise FormatChangedError(self.name, operation, f"{stamp}: {exc}", raw) from exc
            if start <= bar.date <= end:
                found[bar.date] = bar
        return [found[date] for date in sorted(found)]

    def _call(self, operation: str, code: str, start: dt.date, end: dt.date) -> pd.DataFrame | None:
        """yfinance를 부른다. 일시 장애는 재시도하고, 자료가 없으면 `None`을 돌려준다."""
        for delay in (*RETRY_DELAYS, None):
            self._wait_turn()
            try:
                return self._fetch(code, start, end)
            except YFTickerMissingError as exc:
                # 없는 종목(시간대를 못 찾음)과 기간에 자료가 없는 경우다.
                # 일시 장애가 같은 예외로 올 수도 있어 눈에 띄게 남긴다
                logger.warning(
                    "%s %s %s: 자료 없음으로 처리(%s: %s)",
                    self.name,
                    operation,
                    code,
                    type(exc).__name__,
                    exc,
                )
                return None
            # `JSONDecodeError`가 `ValueError`의 자식이라 일시 장애를 먼저 거른다
            except _TEMPORARY as exc:
                cause = f"{type(exc).__name__}: {exc}"
            except (YFException, *_UNEXPECTED) as exc:
                raise FormatChangedError(
                    self.name, operation, f"{type(exc).__name__}: {exc}"
                ) from exc
            if delay is None:
                break
            logger.warning("%s %s: %s, %.0f초 뒤 재시도", self.name, operation, cause, delay)
            self._sleep(delay)
        raise TemporaryError(self.name, operation, f"{len(RETRY_DELAYS)}회 재시도 후 실패: {cause}")

    def _wait_turn(self) -> None:
        # 잠금을 쥔 채로 쉬어야 다른 스레드도 간격을 지킨다
        with self._lock:
            wait = self._next_at - self._clock()
            if wait > 0:
                self._sleep(wait)
            self._next_at = self._clock() + MIN_INTERVAL
