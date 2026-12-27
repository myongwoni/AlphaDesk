import datetime as dt
import json
import logging
from collections.abc import Callable
from pathlib import Path

import pandas as pd
import pytest
from yfinance.exceptions import (
    YFInvalidPeriodError,
    YFPricesMissingError,
    YFRateLimitError,
    YFTzMissingError,
)

from alpha_desk import routing
from alpha_desk.adapters import yahoo
from alpha_desk.adapters.http import RETRY_DELAYS
from alpha_desk.adapters.yahoo import MIN_INTERVAL, YahooAdapter
from alpha_desk.config import Config
from alpha_desk.domain import (
    DailyBar,
    FormatChangedError,
    MacroPoint,
    Market,
    NotSupportedError,
    SymbolKind,
    TemporaryError,
)
from tests import adapter_contract as contract

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "yahoo"
NOW = dt.datetime(2026, 12, 26, 3, 0, tzinfo=dt.UTC)
# SPY 표본은 12-11부터 12-24까지 10거래일이다(오름차순)
START = dt.date(2026, 12, 11)
END = dt.date(2026, 12, 26)

Respond = Callable[[int], pd.DataFrame]


def _sample(name: str) -> pd.DataFrame:
    """표본 CSV를 yfinance가 주는 표(시간대가 붙은 날짜 색인)로 읽는다."""
    table = pd.read_csv(FIXTURES / f"{name}.csv", index_col="Date")
    table.index = pd.DatetimeIndex(
        [pd.Timestamp(text).tz_convert("America/New_York") for text in table.index], name="Date"
    )
    return table


def _always(table: pd.DataFrame) -> Respond:
    return lambda _count: table


def _raising(error: Exception) -> Respond:
    def respond(_count: int) -> pd.DataFrame:
        raise error

    return respond


class FakeYahoo:
    """가짜 yfinance. 부른 인자를 적어 두고 `respond`의 표를 돌려준다."""

    def __init__(self, respond: Respond) -> None:
        self.respond = respond
        self.calls: list[tuple[str, dt.date, dt.date]] = []
        self.sleeps: list[float] = []
        self.time = 0.0

    def fetch(self, code: str, start: dt.date, end: dt.date) -> pd.DataFrame:
        self.calls.append((code, start, end))
        return self.respond(len(self.calls))

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.time += seconds

    def adapter(self) -> YahooAdapter:
        config = Config(_env_file=None, db_path="unused.db")
        return YahooAdapter(
            config, fetch=self.fetch, sleep=self.sleep, clock=lambda: self.time, now=lambda: NOW
        )


def _spy(server: FakeYahoo, start: dt.date = START, end: dt.date = END) -> list[DailyBar]:
    return server.adapter().daily_bars(Market.US, SymbolKind.ETF, "SPY", start, end)


# --- 계약 테스트(어댑터 명세 7절). 인증과 연속 조회는 yfinance에 없어 해당하지 않는다 ---


@pytest.mark.parametrize(
    ("sample", "kind", "code"),
    [("SPY", SymbolKind.ETF, "SPY"), ("GSPC", SymbolKind.INDEX, "^GSPC")],
)
def test_contract_normal(sample: str, kind: SymbolKind, code: str) -> None:
    server = FakeYahoo(_always(_sample(sample)))
    adapter = server.adapter()
    start, end = dt.date(2023, 1, 1), END
    contract.check_normal(
        lambda: adapter.daily_bars(Market.US, kind, code, start, end), DailyBar, 10
    )
    assert server.calls == [(code, start, end)]


@pytest.mark.parametrize("column", ["Open", "High", "Low", "Close", "Volume"])
def test_contract_missing_column(column: str) -> None:
    # 열 이름이 바뀐 경우다
    server = FakeYahoo(_always(_sample("SPY").rename(columns={column: f"{column}2"})))
    error = contract.check_missing_field(lambda: _spy(server))
    assert column in error.cause
    assert error.adapter == "yahoo" and error.operation == "daily_bars"
    assert error.raw_response is not None and f"{column}2" in error.raw_response


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("연결 실패"),
        TimeoutError(),
        YFRateLimitError(),
        json.JSONDecodeError("x", "", 0),
    ],
)
def test_contract_temporary(error: Exception) -> None:
    server = FakeYahoo(_raising(error))
    raised = contract.check_temporary(lambda: _spy(server), lambda: len(server.calls))
    assert type(error).__name__ in raised.cause
    # 재시도 사이에 1초, 2초, 4초를 쉰다(호출 간격 1초는 그 안에 들어간다)
    assert server.sleeps == list(RETRY_DELAYS)


@pytest.mark.parametrize(
    "respond",
    [
        _raising(YFTzMissingError("NOPE")),  # 없는 종목
        _raising(YFPricesMissingError("SPY", "(1d 2030-01-01 -> 2030-01-05)")),  # 기간에 자료 없음
        _always(pd.DataFrame()),
        _always(_sample("SPY").iloc[0:0]),
    ],
)
def test_contract_empty(respond: Respond) -> None:
    server = FakeYahoo(respond)
    contract.check_empty(lambda: _spy(server))
    assert len(server.calls) == 1 and server.sleeps == []


# --- 변환 ---


def test_bars_round_prices_to_four_decimals() -> None:
    bars = _spy(FakeYahoo(_always(_sample("SPY"))))
    # 원본은 472.05999755859375처럼 부동소수 잡음이 있다
    assert bars[0] == DailyBar(
        date=dt.date(2026, 12, 11),
        open=702.84,
        high=711.43,
        low=701.79,
        close=705.29,
        volume=61188900,
        trade_value=None,
    )
    assert type(bars[0].volume) is int and type(bars[0].close) is float


def test_bars_use_close_not_adjusted_close() -> None:
    # 12-11의 `Adj Close`는 배당을 반영해 702.998이다
    assert _spy(FakeYahoo(_always(_sample("SPY"))))[0].close == 705.29


def test_bars_use_local_date() -> None:
    # 서울 12-24 00:00은 UTC로 12-23 15:00이다. 현지 날짜인 12-24를 써야 한다
    table = _sample("SPY").tail(1)
    table.index = pd.DatetimeIndex([pd.Timestamp("2026-12-24 00:00", tz="Asia/Seoul")])
    assert [bar.date for bar in _spy(FakeYahoo(_always(table)))] == [dt.date(2026, 12, 24)]


def test_bars_keep_zero_index_volume() -> None:
    server = FakeYahoo(_always(_sample("GSPC")))
    bars = server.adapter().daily_bars(
        Market.US, SymbolKind.INDEX, "^GSPC", dt.date(2023, 5, 24), dt.date(2023, 5, 24)
    )
    assert [(bar.date, bar.close, bar.volume) for bar in bars] == [
        (dt.date(2023, 5, 24), 4115.2402, 0)
    ]


def test_bars_drop_rows_out_of_range_and_duplicates() -> None:
    table = _sample("SPY")
    table = pd.concat([table.iloc[::-1], table.tail(1)])  # 역순에 마지막 행을 한 번 더
    bars = _spy(FakeYahoo(_always(table)), dt.date(2026, 12, 22), dt.date(2026, 12, 23))
    assert [bar.date for bar in bars] == [dt.date(2026, 12, 22), dt.date(2026, 12, 23)]


def test_bars_start_after_end_does_not_call() -> None:
    server = FakeYahoo(_always(_sample("SPY")))
    assert _spy(server, END, START) == []
    assert server.calls == []


# --- 형식 변경 ---


def test_nan_price_raises_format_changed() -> None:
    table = _sample("SPY")
    table.loc[table.index[3], "Close"] = float("nan")
    with pytest.raises(FormatChangedError) as info:
        _spy(FakeYahoo(_always(table)))
    assert "Close" in info.value.cause and "2026-12-16" in info.value.cause


def test_fractional_volume_raises_format_changed() -> None:
    table = _sample("SPY").astype({"Volume": "float64"})
    table.loc[table.index[0], "Volume"] = 0.5
    with pytest.raises(FormatChangedError) as info:
        _spy(FakeYahoo(_always(table)))
    assert "Volume" in info.value.cause


def test_non_date_index_raises_format_changed() -> None:
    with pytest.raises(FormatChangedError) as info:
        _spy(FakeYahoo(_always(_sample("SPY").reset_index(drop=True))))
    assert "날짜" in info.value.cause


def test_other_yfinance_error_raises_format_changed_without_retry() -> None:
    server = FakeYahoo(_raising(YFInvalidPeriodError("SPY", "1d", "5d, 1mo")))
    with pytest.raises(FormatChangedError):
        _spy(server)
    assert len(server.calls) == 1


@pytest.mark.parametrize(
    "error",
    [
        KeyError("chart"),
        IndexError("list index out of range"),
        TypeError("'NoneType' object is not subscriptable"),
        AttributeError("'NoneType' object has no attribute 'get'"),
        ValueError("바뀐 응답"),
    ],
)
def test_unexpected_error_raises_format_changed_without_retry(error: Exception) -> None:
    # 응답 구조가 달라지면 yfinance가 이런 예외를 그대로 던진다
    server = FakeYahoo(_raising(error))
    with pytest.raises(FormatChangedError) as info:
        _spy(server)
    assert type(error).__name__ in info.value.cause
    assert info.value.adapter == "yahoo" and info.value.operation == "daily_bars"
    assert len(server.calls) == 1 and server.sleeps == []


def test_no_data_is_logged_as_warning(caplog: pytest.LogCaptureFixture) -> None:
    server = FakeYahoo(_raising(YFTzMissingError("NOPE")))
    with caplog.at_level(logging.WARNING, logger="alpha_desk.adapters.yahoo"):
        assert _spy(server) == []
    record = caplog.records[-1]
    assert record.levelno == logging.WARNING
    assert "YFTzMissingError" in record.getMessage() and "NOPE" in record.getMessage()


# --- 재시도와 호출 간격 ---


def test_temporary_error_recovers_on_retry() -> None:
    def respond(count: int) -> pd.DataFrame:
        if count < 3:
            raise ConnectionError("연결 실패")
        return _sample("SPY")

    server = FakeYahoo(respond)
    assert len(_spy(server)) == 10
    assert len(server.calls) == 3 and server.sleeps == [1.0, 2.0]


def test_calls_keep_min_interval() -> None:
    server = FakeYahoo(_always(_sample("SPY")))
    adapter = server.adapter()
    for _ in range(3):
        adapter.daily_bars(Market.US, SymbolKind.ETF, "SPY", START, END)
    assert server.sleeps == [MIN_INTERVAL, MIN_INTERVAL]


# --- 지원 범위, 점검, 기본 함수 ---


def test_kr_market_is_not_supported() -> None:
    server = FakeYahoo(_always(_sample("SPY")))
    with pytest.raises(NotSupportedError):
        server.adapter().daily_bars(Market.KR, SymbolKind.STOCK, "005930", START, END)
    assert server.calls == []


def test_check_fetches_recent_five_days_of_spy() -> None:
    server = FakeYahoo(_always(_sample("SPY")))
    adapter = server.adapter()
    assert adapter.name == "yahoo" and adapter.available()
    adapter.check()
    assert server.calls == [("SPY", dt.date(2026, 12, 21), dt.date(2026, 12, 26))]


def test_check_empty_bars_raises_format_changed() -> None:
    with pytest.raises(FormatChangedError):
        FakeYahoo(_raising(YFTzMissingError("SPY"))).adapter().check()


def test_check_network_failure_raises_temporary() -> None:
    with pytest.raises(TemporaryError):
        FakeYahoo(_raising(ConnectionError("연결 실패"))).adapter().check()


def test_fetch_history_passes_exclusive_end_and_unadjusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """기본 함수는 종료일 하루 뒤를 넘기고 `auto_adjust=False`로 받는다. 실제 호출은 막는다."""
    seen: dict[str, object] = {}

    class FakeTicker:
        def __init__(self, code: str) -> None:
            seen["code"] = code

        def history(self, **options: object) -> pd.DataFrame:
            seen.update(options)
            return _sample("SPY")

    monkeypatch.setattr(yahoo, "_setup_yfinance", lambda: seen.update(setup=True))
    monkeypatch.setattr(yahoo.yf, "Ticker", FakeTicker)
    assert len(yahoo.fetch_history("^GSPC", START, dt.date(2026, 12, 24))) == 10
    assert seen == {
        "setup": True,
        "code": "^GSPC",
        "start": "2026-12-11",
        "end": "2026-12-25",
        "interval": "1d",
        "auto_adjust": False,
    }


def test_setup_moves_cache_into_project_and_raises_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    locations: list[str] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(yahoo, "_setup_done", False)
    monkeypatch.setattr(yahoo.yf, "set_tz_cache_location", locations.append)
    debug = yahoo.yf.config.debug
    before = debug.hide_exceptions
    debug.hide_exceptions = True  # 이 설정 객체는 monkeypatch로 되돌릴 수 없어 직접 되돌린다
    try:
        yahoo._setup_yfinance()
        yahoo._setup_yfinance()  # 두 번째는 아무것도 하지 않는다
        # 실행한 폴더(`tmp_path`)가 아니라 프로젝트 루트 아래다
        assert locations == [str(PROJECT_ROOT / ".tmp" / "yfinance-cache")]
        assert debug.hide_exceptions is False
    finally:
        debug.hide_exceptions = before


def test_yahoo_is_registered(config: Config) -> None:
    routing.register_adapters(config)
    assert isinstance(routing.get("yahoo"), YahooAdapter)


# --- 거시지표 ---

MACRO_CODES = ("^TNX", "DX-Y.NYB", "CL=F", "^VIX")


def _macro_sample(code: str) -> pd.DataFrame:
    """거시 표본을 yfinance의 표로 만든다. 12-11부터 12-26까지 12행이고 휴일은 종가가 비어 있다.

    표본에는 사전 확인에서 받은 종가만 있다. 나머지 가격 열은 종가로 채우고 거래량은 0으로 둔다.
    """
    closes = json.loads((FIXTURES / "macro_close.json").read_text(encoding="utf-8"))[code]
    index = pd.DatetimeIndex(
        [pd.Timestamp(day, tz="America/New_York") for day in closes], name="Date"
    )
    values = [float("nan") if close is None else close for close in closes.values()]
    table = pd.DataFrame({name: values for name in ("Open", "High", "Low", "Close")}, index=index)
    table["Volume"] = 0
    return table


def _macro(
    server: FakeYahoo, code: str = "^TNX", start: dt.date = START, end: dt.date = END
) -> list[MacroPoint]:
    return server.adapter().macro_points(code, start, end)


@pytest.mark.parametrize(
    ("code", "count", "first", "last"),
    [
        ("^TNX", 10, (dt.date(2026, 12, 11), 4.883), (dt.date(2026, 12, 24), 5.028)),
        ("DX-Y.NYB", 9, (dt.date(2026, 12, 14), 105.92), (dt.date(2026, 12, 24), 106.06)),
        ("CL=F", 9, (dt.date(2026, 12, 14), 77.52), (dt.date(2026, 12, 24), 80.93)),
        ("^VIX", 9, (dt.date(2026, 12, 14), 24.61), (dt.date(2026, 12, 24), 14.82)),
    ],
)
def test_macro_points_return_close_and_drop_missing_days(
    code: str, count: int, first: tuple[dt.date, float], last: tuple[dt.date, float]
) -> None:
    server = FakeYahoo(_always(_macro_sample(code)))
    points = contract.check_normal(lambda: _macro(server, code), MacroPoint, count)
    assert (points[0].date, points[0].value) == first
    assert (points[-1].date, points[-1].value) == last
    assert server.calls == [(code, START, END)]  # 지표 하나에 한 번이다


def test_macro_points_need_only_close_column() -> None:
    table = _macro_sample("^VIX")[["Close"]]
    assert len(_macro(FakeYahoo(_always(table)), "^VIX")) == 9


def test_macro_points_round_to_four_decimals() -> None:
    table = _macro_sample("^TNX")
    table.loc[table.index[0], "Close"] = 4.883000087738037
    assert _macro(FakeYahoo(_always(table)))[0].value == 4.883


def test_macro_points_keep_latest_bar_like_daily_bars() -> None:
    # 일봉과 같이 진행 중인 봉을 빼지 않는다. 현재 시각(12-26)과 같은 날의 봉도 돌려준다
    table = _macro_sample("^TNX")
    table.loc[table.index[-1], "Close"] = 5.04
    assert _macro(FakeYahoo(_always(table)))[-1] == MacroPoint(date=NOW.date(), value=5.04)


def test_macro_points_drop_rows_out_of_range_and_duplicates() -> None:
    table = _macro_sample("^TNX")
    table = pd.concat([table.iloc[::-1], table.tail(3)])
    points = _macro(FakeYahoo(_always(table)), "^TNX", dt.date(2026, 12, 22), dt.date(2026, 12, 23))
    assert [(point.date.day, point.value) for point in points] == [(22, 5.011), (23, 5.028)]


def test_macro_points_start_after_end_does_not_call() -> None:
    server = FakeYahoo(_always(_macro_sample("^TNX")))
    assert _macro(server, "^TNX", END, START) == []
    assert server.calls == []


def test_macro_points_missing_close_column_raises_format_changed() -> None:
    table = _macro_sample("^TNX").rename(columns={"Close": "Close2"})
    error = contract.check_missing_field(lambda: _macro(FakeYahoo(_always(table))))
    assert "Close" in error.cause and error.operation == "macro_points"


@pytest.mark.parametrize("value", [float("inf"), "4.9"])
def test_macro_points_non_numeric_close_raises_format_changed(value: object) -> None:
    table = _macro_sample("^TNX").astype({"Close": "object"})
    table.loc[table.index[3], "Close"] = value
    with pytest.raises(FormatChangedError) as info:
        _macro(FakeYahoo(_always(table)))
    assert "Close" in info.value.cause and "2026-12-16" in info.value.cause


def test_macro_points_non_date_index_raises_format_changed() -> None:
    with pytest.raises(FormatChangedError) as info:
        _macro(FakeYahoo(_always(_macro_sample("^TNX").reset_index(drop=True))))
    assert "날짜" in info.value.cause


def test_macro_points_all_missing_or_no_data_returns_empty() -> None:
    table = _macro_sample("^TNX")
    table["Close"] = float("nan")
    contract.check_empty(lambda: _macro(FakeYahoo(_always(table))))
    contract.check_empty(lambda: _macro(FakeYahoo(_raising(YFTzMissingError("^NOPE"))), "^NOPE"))


def test_macro_points_network_failure_retries_then_temporary() -> None:
    server = FakeYahoo(_raising(ConnectionError("연결 실패")))
    error = contract.check_temporary(lambda: _macro(server), lambda: len(server.calls))
    assert error.operation == "macro_points"
