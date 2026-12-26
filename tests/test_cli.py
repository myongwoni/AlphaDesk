import datetime as dt

import pytest
from sqlalchemy import select

from alpha_desk import routing
from alpha_desk.cli import main
from alpha_desk.config import Config
from alpha_desk.db import create_db_engine
from alpha_desk.domain import AuthError, DailyBar, Market, RunStatus, SymbolKind
from alpha_desk.models import CollectRun

TODAY = dt.date(2026, 12, 24)


class FakeSource:
    """제공자 코드별로 정해 둔 일봉이나 오류를 돌려주고, 받은 호출을 적어 두는 가짜 어댑터."""

    def __init__(self, name: str, closes: dict[str, list[float]], available: bool = True) -> None:
        self.name = name
        self.bars = {code: _bars(values) for code, values in closes.items()}
        self.error: Exception | None = None
        self.calls: list[tuple[str, dt.date, dt.date]] = []
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        return None

    def daily_bars(
        self, market: Market, kind: SymbolKind, code: str, start: dt.date, end: dt.date
    ) -> list[DailyBar]:
        assert (market, kind) == (Market.US, SymbolKind.STOCK)
        self.calls.append((code, start, end))
        if self.error:
            raise self.error
        return [bar for bar in self.bars.get(code, []) if start <= bar.date <= end]


def _bars(closes: list[float]) -> list[DailyBar]:
    """`TODAY`에서 끝나는 평일의 일봉. 종가는 오래된 날짜부터 적는다."""
    days: list[dt.date] = []
    day = TODAY
    while len(days) < len(closes):
        if day.weekday() < 5:
            days.append(day)
        day -= dt.timedelta(days=1)
    return [
        DailyBar(date=day, open=close, high=close, low=close, close=close, volume=1000)
        for day, close in zip(reversed(days), closes, strict=True)
    ]


def _compare(
    monkeypatch: pytest.MonkeyPatch, config: Config, *fakes: FakeSource, args: tuple[str, ...] = ()
) -> int:
    """가짜 어댑터를 등록하고 `compare SPY`를 실행한다."""
    monkeypatch.setenv("DB_PATH", str(config.db_path))
    monkeypatch.setattr(
        routing, "ADAPTER_FACTORIES", [lambda _config, fake=fake: fake for fake in fakes]
    )
    return main(["compare", "spy", *args], env_file=None, today=TODAY)


def test_run_job_records_history(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", str(config.db_path))
    assert main(["run", "cleanup"], env_file=None) == 0
    engine = create_db_engine(config)
    with engine.connect() as connection:
        rows = connection.execute(select(CollectRun.job, CollectRun.status)).all()
    engine.dispose()
    assert rows == [("cleanup", RunStatus.SUCCESS)]


def test_missing_db_path_exits_with_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DB_PATH", raising=False)
    assert main(["run", "cleanup"], env_file=None) == 1
    assert "DB_PATH" in capsys.readouterr().err


def test_unknown_job_is_rejected(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", str(config.db_path))
    with pytest.raises(SystemExit):
        main(["run", "nope"], env_file=None)


def test_compare_prints_summary_and_largest_diffs(
    config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 12-15(화)부터 12-24(목)까지 평일 8개. 차이는 0, 0, 0, 0.1, 0, 0.2, 0.3, 1.0(%)
    kiwoom = FakeSource("kiwoom", {"NY:SPY": [100, 100, 100, 100.1, 100, 100.2, 100.3, 101]})
    yahoo = FakeSource("yahoo", {"SPY": [100.0] * 8})
    assert _compare(monkeypatch, config, kiwoom, yahoo) == 0
    out = capsys.readouterr().out
    lines = [line.split() for line in out.splitlines()]
    assert "SPY 종가 비교: kiwoom NY:SPY / yahoo SPY" in out
    assert "비교 기간: 2026-12-15 ~ 2026-12-24" in out
    assert "공통 날짜: 8일" in out
    assert "최대 차이: 1.0000%" in out
    assert "평균 차이: 0.2000%" in out
    # 차이가 큰 순서로 다섯 개만 나온다
    assert lines[-5:] == [
        ["2026-12-24", "101.0000", "100.0000", "1.0000"],
        ["2026-12-23", "100.3000", "100.0000", "0.3000"],
        ["2026-12-22", "100.2000", "100.0000", "0.2000"],
        ["2026-12-18", "100.1000", "100.0000", "0.1000"],
        ["2026-12-15", "100.0000", "100.0000", "0.0000"],
    ]
    # 거래소는 나스닥, 뉴욕 순으로 찾고, 기간은 250 × 1.5 + 10일 전부터 오늘까지다
    start = TODAY - dt.timedelta(days=385)
    assert kiwoom.calls == [("ND:SPY", start, TODAY), ("NY:SPY", start, TODAY)]
    assert yahoo.calls == [("SPY", start, TODAY)]
    assert not config.db_path.exists()  # DB를 만들지 않는다


def test_compare_uses_latest_common_days(
    config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # yahoo에는 마지막 날(12-24)이 없다. 공통 날짜 4개 가운데 최근 2개(12-22, 12-23)만 비교한다
    kiwoom = FakeSource("kiwoom", {"ND:SPY": [110, 100, 101, 102, 103]})
    yahoo = FakeSource("yahoo", {"SPY": [100, 100, 100, 100, 100]})
    yahoo.bars["SPY"] = yahoo.bars["SPY"][:-1]
    assert _compare(monkeypatch, config, kiwoom, yahoo, args=("--days", "2")) == 0
    out = capsys.readouterr().out
    assert "비교 기간: 2026-12-22 ~ 2026-12-23" in out
    assert "공통 날짜: 2일" in out
    assert "최대 차이: 2.0000%" in out
    assert "평균 차이: 1.5000%" in out
    assert "차이가 큰 날짜 2개" in out


def test_compare_adapter_error_exits_with_reason(
    config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    kiwoom = FakeSource("kiwoom", {})
    kiwoom.error = AuthError("kiwoom", "daily_bars", "등록되지 않은 IP입니다", raw_response="원문")
    yahoo = FakeSource("yahoo", {"SPY": [100.0]})
    assert _compare(monkeypatch, config, kiwoom, yahoo) == 1
    captured = capsys.readouterr()
    assert "kiwoom: 조회 실패(auth)" in captured.err
    assert "등록되지 않은 IP입니다" in captured.err
    assert "원문" not in captured.err  # 응답 원문은 내지 않는다
    assert "종가 비교" not in captured.out


def test_compare_unexpected_error_is_not_caught(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    kiwoom = FakeSource("kiwoom", {})
    kiwoom.error = RuntimeError("버그")
    with pytest.raises(RuntimeError):
        _compare(monkeypatch, config, kiwoom, FakeSource("yahoo", {"SPY": [100.0]}))


def test_compare_unavailable_adapter_exits_with_reason(
    config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    kiwoom = FakeSource("kiwoom", {"ND:SPY": [100.0]}, available=False)
    yahoo = FakeSource("yahoo", {"SPY": [100.0]})
    assert _compare(monkeypatch, config, kiwoom, yahoo) == 1
    assert "kiwoom: 미설정" in capsys.readouterr().err
    assert kiwoom.calls == []


def test_compare_empty_result_exits_with_reason(
    config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 두 쪽 모두 비면 두 원인을 다 알린다
    kiwoom = FakeSource("kiwoom", {})
    yahoo = FakeSource("yahoo", {})
    assert _compare(monkeypatch, config, kiwoom, yahoo) == 1
    err = capsys.readouterr().err
    assert "kiwoom: ND:SPY, NY:SPY, NA:SPY의 일봉이 없습니다" in err
    assert "yahoo: SPY의 일봉이 없습니다" in err
    assert [code for code, _, _ in kiwoom.calls] == ["ND:SPY", "NY:SPY", "NA:SPY"]


def test_compare_no_common_dates_exits_with_reason(
    config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    kiwoom = FakeSource("kiwoom", {"ND:SPY": [100.0, 100.0]})
    yahoo = FakeSource("yahoo", {"SPY": [100.0, 100.0]})
    kiwoom.bars["ND:SPY"] = kiwoom.bars["ND:SPY"][:1]
    yahoo.bars["SPY"] = yahoo.bars["SPY"][1:]
    assert _compare(monkeypatch, config, kiwoom, yahoo) == 1
    assert "공통 날짜가 없습니다" in capsys.readouterr().err


def test_compare_rejects_non_positive_days(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit):
        _compare(monkeypatch, config, args=("--days", "0"))
