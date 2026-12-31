import datetime as dt
import json
import logging
import threading
import time
from collections.abc import Callable

import pytest
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from alpha_desk import alerts, briefing, leading, queries, routing, settings
from alpha_desk.collectors import FormatChange, disclosures, flows, news, prices, sectors
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import (
    AuthError,
    ErrorKind,
    FormatChangedError,
    Market,
    Message,
    NotSupportedError,
    RunStatus,
    SymbolKind,
    TemporaryError,
)
from alpha_desk.models import CollectRun, News, NewsSummary, Symbol
from alpha_desk.scheduler import (
    JOBS,
    KST,
    STALE_RUN_MESSAGE,
    Job,
    JobContext,
    JobResult,
    Schedule,
    Scheduler,
    briefing_kr,
    briefing_us,
    cleanup,
    collect_kr,
    collect_news,
    collect_us,
    delete_old_news,
    delete_old_runs,
    disclosures_kr,
    disclosures_us,
    every_30_minutes,
    fail_stale_runs,
)

DAILY_4AM = Schedule(dt.time(4, 0))


@pytest.fixture
def context(config: Config, engine: Engine) -> JobContext:
    return JobContext(config=config, session_factory=create_session_factory(engine))


def _scheduler(context: JobContext, func: object) -> Scheduler:
    return Scheduler(context, [Job("sample", "시험 작업", func, DAILY_4AM)])  # type: ignore[arg-type]


def _runs(session: Session) -> list[CollectRun]:
    session.expire_all()
    return list(session.scalars(select(CollectRun).order_by(CollectRun.id)))


def _add_run(session: Session, status: RunStatus, started_at: dt.datetime) -> None:
    session.add(CollectRun(job="sample", started_at=started_at, status=status))
    session.commit()


def test_run_job_success_records_count(context: JobContext, session: Session) -> None:
    assert _scheduler(context, lambda _: JobResult(row_count=3)).run_job("sample") is True
    (run,) = _runs(session)
    assert (run.job, run.status, run.row_count) == ("sample", RunStatus.SUCCESS, 3)
    assert run.finished_at is not None and run.finished_at >= run.started_at
    assert run.error_kind is None and run.error_message is None


def test_run_job_failed_targets_records_failed(context: JobContext, session: Session) -> None:
    result = JobResult(row_count=2, failed_targets=("005930", "AAPL"))
    _scheduler(context, lambda _: result).run_job("sample")
    (run,) = _runs(session)
    assert (run.status, run.row_count) == (RunStatus.FAILED, 2)
    assert "005930" in run.error_message and "AAPL" in run.error_message


def test_run_job_exception_records_unexpected(context: JobContext, session: Session) -> None:
    def boom(_: JobContext) -> JobResult:
        raise RuntimeError("터짐")

    assert _scheduler(context, boom).run_job("sample") is True  # 밖으로 던지지 않는다
    (run,) = _runs(session)
    assert (run.status, run.error_kind, run.error_message) == (
        RunStatus.FAILED,
        ErrorKind.UNEXPECTED,
        "터짐",
    )
    assert run.finished_at is not None


def test_run_job_adapter_error_records_its_kind(context: JobContext, session: Session) -> None:
    def boom(_: JobContext) -> JobResult:
        raise AuthError("kiwoom", "daily_bars", "키 만료")

    _scheduler(context, boom).run_job("sample")
    (run,) = _runs(session)
    assert (run.status, run.error_kind) == (RunStatus.FAILED, ErrorKind.AUTH)
    assert "키 만료" in run.error_message


def test_run_job_records_adapters_on_success(context: JobContext, session: Session) -> None:
    result = JobResult(row_count=4, adapters=("kiwoom", "yahoo"))
    _scheduler(context, lambda _: result).run_job("sample")
    (run,) = _runs(session)
    assert (run.status, run.adapter, run.raw_response) == (RunStatus.SUCCESS, "kiwoom, yahoo", None)


def test_run_job_success_keeps_format_changed_trace(context: JobContext, session: Session) -> None:
    # 다른 어댑터가 대신 받아 실패 대상이 없는 경우다. 상태는 성공 그대로다
    result = JobResult(
        row_count=4,
        adapters=("kiwoom", "yahoo"),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response="원본",
    )
    _scheduler(context, lambda _: result).run_job("sample")
    (run,) = _runs(session)
    assert (run.status, run.row_count, run.error_message) == (RunStatus.SUCCESS, 4, None)
    assert (run.error_kind, run.raw_response) == (ErrorKind.FORMAT_CHANGED, "원본")


def test_run_job_failed_targets_records_kind_and_raw_response(
    context: JobContext, session: Session
) -> None:
    result = JobResult(
        row_count=1,
        failed_targets=("KR:005930",),
        adapters=("kiwoom",),
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response='{"return_code": 0}',
    )
    _scheduler(context, lambda _: result).run_job("sample")
    (run,) = _runs(session)
    assert (run.status, run.row_count, run.adapter) == (RunStatus.FAILED, 1, "kiwoom")
    assert (run.error_kind, run.raw_response) == (ErrorKind.FORMAT_CHANGED, '{"return_code": 0}')
    assert "KR:005930" in run.error_message


def test_run_job_format_changed_exception_records_raw_response(
    context: JobContext, session: Session
) -> None:
    def boom(_: JobContext) -> JobResult:
        raise FormatChangedError("kiwoom", "daily_bars", "종가 없음", raw_response="원본")

    _scheduler(context, boom).run_job("sample")
    (run,) = _runs(session)
    assert (run.error_kind, run.adapter, run.raw_response) == (
        ErrorKind.FORMAT_CHANGED,
        "kiwoom",
        "원본",
    )


def test_run_job_already_running_is_skipped(context: JobContext, session: Session) -> None:
    started, release = threading.Event(), threading.Event()

    def slow(_: JobContext) -> JobResult:
        started.set()
        release.wait(timeout=5)
        return JobResult()

    scheduler = _scheduler(context, slow)
    thread = threading.Thread(target=scheduler.run_job, args=("sample",))
    thread.start()
    try:
        assert started.wait(timeout=5)
        assert scheduler.running_jobs() == ["sample"]
        assert scheduler.run_job("sample") is False
        assert len(_runs(session)) == 1  # 건너뛴 실행은 기록하지 않는다
    finally:
        release.set()
        thread.join(timeout=5)
    assert scheduler.running_jobs() == []
    assert [run.status for run in _runs(session)] == [RunStatus.SUCCESS]


def test_run_job_unknown_name_raises(context: JobContext) -> None:
    with pytest.raises(KeyError):
        _scheduler(context, lambda _: JobResult()).run_job("nope")


def test_run_now_without_running_scheduler_runs_inline(
    context: JobContext, session: Session
) -> None:
    _scheduler(context, lambda _: JobResult(row_count=1)).run_now("sample")
    assert [run.status for run in _runs(session)] == [RunStatus.SUCCESS]


class _BlockingJob:
    """첫 실행은 `release`를 기다리고, 받은 인자를 실행마다 적어 두는 작업 함수."""

    def __init__(self, fail_first: bool = False) -> None:
        self.started, self.release = threading.Event(), threading.Event()
        self.calls: list[dict[str, object]] = []
        self._fail_first = fail_first

    def __call__(self, _: JobContext, **options: object) -> JobResult:
        self.calls.append(options)
        if len(self.calls) == 1:
            self.started.set()
            self.release.wait(timeout=5)
            if self._fail_first:
                raise RuntimeError("터짐")
        return JobResult()

    def run_first(self, scheduler: Scheduler) -> threading.Thread:
        """정기 실행처럼 다른 스레드에서 시작해 두고, 실행에 들어가기를 기다린다."""
        thread = threading.Thread(target=scheduler.run_job, args=("sample",))
        thread.start()
        assert self.started.wait(timeout=5)
        return thread

    def finish(self, thread: threading.Thread) -> None:
        self.release.set()
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_run_now_while_running_runs_once_after_it_ends(
    context: JobContext, session: Session
) -> None:
    job = _BlockingJob()
    scheduler = _scheduler(context, job)
    thread = job.run_first(scheduler)
    try:
        for _ in range(3):  # 여러 번 요청해도 한 번만 더 실행한다
            scheduler.run_now("sample")
        assert len(job.calls) == 1 and len(_runs(session)) == 1
    finally:
        job.finish(thread)
    assert len(job.calls) == 2
    assert [run.status for run in _runs(session)] == [RunStatus.SUCCESS, RunStatus.SUCCESS]
    assert scheduler.running_jobs() == [] and scheduler._requests == {}
    scheduler.run_job("sample")  # 요청이 남아 있지 않아 한 번만 실행한다
    assert len(job.calls) == 3


def test_run_now_while_running_runs_after_a_failed_run(
    context: JobContext, session: Session
) -> None:
    job = _BlockingJob(fail_first=True)
    scheduler = _scheduler(context, job)
    thread = job.run_first(scheduler)
    try:
        scheduler.run_now("sample")
    finally:
        job.finish(thread)
    assert [run.status for run in _runs(session)] == [RunStatus.FAILED, RunStatus.SUCCESS]
    assert scheduler._requests == {}


def test_run_job_runs_pending_request_when_recording_fails(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, object]] = []

    def func(_: JobContext, **options: object) -> JobResult:
        calls.append(options)
        if len(calls) == 1:
            scheduler.run_now("sample", only_new=True)  # 실행 중에 받은 요청
        return JobResult()

    scheduler = _scheduler(context, func)
    record_finish = scheduler._record_finish

    def fail_first(*args: object, **values: object) -> None:
        if len(calls) == 1:
            raise RuntimeError("이력 기록 실패")
        record_finish(*args, **values)  # type: ignore[arg-type]

    monkeypatch.setattr(scheduler, "_record_finish", fail_first)

    with pytest.raises(RuntimeError, match="이력 기록 실패"):
        scheduler.run_job("sample")

    # 첫 실행의 이력 기록이 실패해도 받아 둔 요청은 실행하고, 요청과 잠금을 남기지 않는다
    assert calls == [{}, {"only_new": True}]
    assert scheduler._requests == {} and scheduler.running_jobs() == []
    assert [run.status for run in _runs(session)] == [RunStatus.RUNNING, RunStatus.SUCCESS]


def test_run_job_stops_when_recording_keeps_failing(
    context: JobContext, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, object]] = []

    def func(_: JobContext, **options: object) -> JobResult:
        calls.append(options)
        if len(calls) <= 2:
            scheduler.run_now("sample")  # 요청으로 시작한 실행 중에도 또 받는다
        return JobResult()

    def fail(*_args: object, **_values: object) -> None:
        raise RuntimeError("이력 기록 실패")

    scheduler = _scheduler(context, func)
    monkeypatch.setattr(scheduler, "_record_finish", fail)

    with pytest.raises(RuntimeError, match="이력 기록 실패"):
        scheduler.run_job("sample")

    # 요청마다 한 번씩만 실행하고 끝난다. 실패한 실행을 되풀이하지 않는다
    assert len(calls) == 3
    assert scheduler._requests == {} and scheduler.running_jobs() == []
    assert len(_runs(session)) == 3


def test_run_now_while_running_keeps_options_and_merges_different_ones(
    context: JobContext,
) -> None:
    job = _BlockingJob()
    scheduler = _scheduler(context, job)
    thread = job.run_first(scheduler)
    try:
        scheduler.run_now("sample", only_new=True)
        scheduler.run_now("sample", only_new=True)
    finally:
        job.finish(thread)
    assert job.calls == [{}, {"only_new": True}]

    # 인자가 다른 요청이 겹치면 인자 없는 실행(전체) 한 번으로 합친다
    job = _BlockingJob()
    scheduler = _scheduler(context, job)
    thread = job.run_first(scheduler)
    try:
        scheduler.run_now("sample", only_new=True)
        scheduler.run_now("sample")
        scheduler.run_now("sample", only_new=True)
    finally:
        job.finish(thread)
    assert job.calls == [{}, {}]


def test_shutdown_drops_requests_received_while_running(
    context: JobContext, session: Session
) -> None:
    job = _BlockingJob()
    scheduler = _scheduler(context, job)
    thread = job.run_first(scheduler)
    try:
        scheduler.run_now("sample")
        scheduler.shutdown(wait_seconds=0)  # 실행 중인 작업을 기다리다 그만둔다
        scheduler.run_now("sample")  # 종료를 시작한 뒤의 요청은 받지 않는다
    finally:
        job.finish(thread)
    assert len(job.calls) == 1 and len(_runs(session)) == 1
    assert scheduler._requests == {}


def test_run_now_with_running_scheduler_runs_after_running_job(
    context: JobContext, session: Session
) -> None:
    job = _BlockingJob()
    scheduler = _scheduler(context, job)
    _add_run(session, RunStatus.SUCCESS, dt.datetime.now(dt.UTC))  # 놓친 실행이 없게 한다
    scheduler.start(dt.datetime.now(dt.UTC))
    try:
        scheduler.run_now("sample")
        assert job.started.wait(timeout=5)
        scheduler.run_now("sample", only_new=True)
        scheduler.run_now("sample", only_new=True)
        job.release.set()
        deadline = time.monotonic() + 5
        while (len(job.calls) < 2 or scheduler.running_jobs()) and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        job.release.set()
        scheduler.shutdown(wait_seconds=5)
    assert job.calls == [{}, {"only_new": True}]
    assert [run.status for run in _runs(session)][1:] == [RunStatus.SUCCESS, RunStatus.SUCCESS]


# --- 알림 연결 ---


class _FakeNotifier:
    """받은 메시지를 적어 두는 가짜 알림 채널. `error`를 넣으면 보낼 때 그 오류를 낸다."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.sent: list[Message] = []
        self.error: Exception | None = None

    def available(self) -> bool:
        return True

    def check(self) -> None:
        return None

    def send(self, message: Message) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append(message)


@pytest.fixture
def notifier(monkeypatch: pytest.MonkeyPatch, config: Config) -> _FakeNotifier:
    """설정된 채널 하나(telegram)."""
    fake = _FakeNotifier("telegram")
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", [lambda _config: fake])
    routing.register_adapters(config)
    return fake


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Market]]:
    """수집기와 알림을 가짜로 바꾸고, 불린 순서를 적어 둔다. 알림은 실패 문구를 돌려준다."""
    seen: list[tuple[str, Market]] = []

    def collector(name: str, row_count: int) -> Callable[..., JobResult]:
        def collect(_context: JobContext, *args: object) -> JobResult:
            # 수급은 시장을 받지 않는다(국내뿐이다)
            market = args[0] if isinstance(args[0], Market) else Market.KR
            seen.append((name, market))
            return JobResult(row_count=row_count, adapters=(name,))

        return collect

    def sender(name: str) -> Callable[..., tuple[str, ...]]:
        def send(_context: JobContext, market: Market, now: dt.datetime) -> tuple[str, ...]:
            assert now.tzinfo is not None
            seen.append((name, market))
            return (f"알림 실패: telegram({name})",)

        return send

    monkeypatch.setattr(prices, "collect", collector("일봉", 3))
    monkeypatch.setattr(flows, "collect", collector("수급", 2))
    monkeypatch.setattr(disclosures, "collect", collector("공시", 1))
    monkeypatch.setattr(sectors, "collect", collector("섹터", 4))
    monkeypatch.setattr(leading, "judge", collector("판정", 6))
    monkeypatch.setattr(alerts, "send_moves", sender("급등락"))
    monkeypatch.setattr(alerts, "send_disclosures", sender("공시 알림"))
    return seen


def test_collect_jobs_run_steps_in_order(
    context: JobContext, calls: list[tuple[str, Market]]
) -> None:
    kr = collect_kr(context)
    assert calls == [
        ("일봉", Market.KR),
        ("급등락", Market.KR),
        ("수급", Market.KR),
        ("섹터", Market.KR),
        ("판정", Market.KR),
    ]
    assert (kr.row_count, kr.adapters) == (15, ("일봉", "수급", "섹터", "판정"))
    assert kr.notes == ("알림 실패: telegram(급등락)",)

    calls.clear()
    us = collect_us(context)
    assert calls == [
        ("일봉", Market.US),
        ("급등락", Market.US),
        ("섹터", Market.US),
        ("판정", Market.US),
    ]
    assert (us.row_count, us.notes) == (13, ("알림 실패: telegram(급등락)",))


@pytest.mark.parametrize(
    ("job", "market", "index", "rest"),
    [
        (collect_kr, Market.KR, "KR:KOSPI", [("수급", Market.KR)]),
        (collect_us, Market.US, "US:SPX", []),
    ],
)
def test_collect_jobs_skip_sectors_when_benchmark_bars_failed(
    monkeypatch: pytest.MonkeyPatch,
    context: JobContext,
    calls: list[tuple[str, Market]],
    job: Callable[[JobContext], JobResult],
    market: Market,
    index: str,
    rest: list[tuple[str, Market]],
) -> None:
    def failing(_context: JobContext, *_args: object) -> JobResult:
        return JobResult(row_count=1, failed_targets=(index,))

    monkeypatch.setattr(prices, "collect", failing)
    result = job(context)
    # 급등락 알림과 수급은 그대로 하고, 섹터 수집과 판정만 하지 않는다
    assert calls == [("급등락", market), *rest]
    assert result.failed_targets == (index, f"{market}:sectors")
    code = index.split(":")[1]
    assert f"섹터 수집·판정 안 함: {market} (기준 지수 {code} 일봉 실패)" in result.notes


def test_collect_jobs_run_sectors_when_other_bars_failed(
    monkeypatch: pytest.MonkeyPatch, context: JobContext, calls: list[tuple[str, Market]]
) -> None:
    def failing(_context: JobContext, *_args: object) -> JobResult:
        # 다른 지수나 종목, 다른 시장의 기준 지수는 섹터 수집을 막지 않는다
        return JobResult(failed_targets=("KR:KOSDAQ", "KR:005930", "US:SPX"))

    monkeypatch.setattr(prices, "collect", failing)
    result = collect_kr(context)
    assert calls[-2:] == [("섹터", Market.KR), ("판정", Market.KR)]
    assert result.failed_targets == ("KR:KOSDAQ", "KR:005930", "US:SPX")


def test_collect_jobs_use_benchmark_setting(
    monkeypatch: pytest.MonkeyPatch,
    context: JobContext,
    session: Session,
    calls: list[tuple[str, Market]],
) -> None:
    settings.put(session, "leading.benchmark", {"KR": "KOSDAQ", "US": "SPX"})
    session.commit()
    monkeypatch.setattr(prices, "collect", lambda *_args: JobResult(failed_targets=("KR:KOSDAQ",)))
    assert collect_kr(context).failed_targets == ("KR:KOSDAQ", "KR:sectors")
    assert ("섹터", Market.KR) not in calls


def test_collect_kr_judges_even_if_some_themes_failed(
    monkeypatch: pytest.MonkeyPatch,
    context: JobContext,
    session: Session,
    calls: list[tuple[str, Market]],
) -> None:
    def partly_failed(_context: JobContext, _market: Market, now: dt.datetime) -> JobResult:
        assert now.tzinfo is not None
        return JobResult(
            row_count=2,
            failed_targets=("KR:theme:155", "KR:theme:남은 3개"),
            adapters=("kiwoom",),
            error_kind=ErrorKind.TEMPORARY,
        )

    monkeypatch.setattr(sectors, "collect", partly_failed)
    _scheduler(context, collect_kr).run_job("sample")

    assert calls[-1] == ("판정", Market.KR)
    (run,) = _runs(session)
    assert (run.status, run.row_count) == (RunStatus.FAILED, 13)
    assert (run.adapter, run.error_kind) == ("일봉, 수급, kiwoom, 판정", ErrorKind.TEMPORARY)
    assert run.error_message.splitlines()[0] == "실패한 대상: KR:theme:155, KR:theme:남은 3개"


def test_collect_kr_records_judge_skip_note_as_success(
    monkeypatch: pytest.MonkeyPatch,
    context: JobContext,
    session: Session,
    calls: list[tuple[str, Market]],
) -> None:
    note = "판정 안 함: KR 26/12/30 (값 있는 그룹 30/264)"
    monkeypatch.setattr(leading, "judge", lambda *_args: JobResult(notes=(note,)))
    _scheduler(context, collect_kr).run_job("sample")
    (run,) = _runs(session)
    assert run.status == RunStatus.SUCCESS
    assert run.error_message.splitlines() == ["알림 실패: telegram(급등락)", note]


def test_disclosure_jobs_send_disclosures_after_collecting(
    context: JobContext, calls: list[tuple[str, Market]]
) -> None:
    kr = disclosures_kr(context)
    us = disclosures_us(context)
    assert calls == [
        ("공시", Market.KR),
        ("공시 알림", Market.KR),
        ("공시", Market.US),
        ("공시 알림", Market.US),
    ]
    assert (kr.row_count, kr.notes) == (1, ("알림 실패: telegram(공시 알림)",))
    assert us.notes == kr.notes


def test_alert_unexpected_error_keeps_collected_result(
    monkeypatch: pytest.MonkeyPatch,
    context: JobContext,
    session: Session,
    calls: list[tuple[str, Market]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    def boom(*_args: object) -> tuple[str, ...]:
        raise RuntimeError("알림 조립 오류")

    monkeypatch.setattr(alerts, "send_moves", boom)
    with caplog.at_level(logging.ERROR, logger="alpha_desk.scheduler"):
        _scheduler(context, collect_kr).run_job("sample")

    (run,) = _runs(session)
    assert (run.status, run.row_count, run.error_kind) == (RunStatus.SUCCESS, 15, None)
    assert run.error_message == "알림 실패: 내부 오류"
    # 남은 단계도 실행한다
    assert [name for name, _ in calls] == ["일봉", "수급", "섹터", "판정"]
    assert "알림 발송 중 내부 오류" in caplog.text and "알림 조립 오류" in caplog.text


def test_run_job_notes_are_recorded_without_changing_status(
    context: JobContext, session: Session
) -> None:
    notes = ("알림 실패: telegram(급등락)", "알림 실패: discord(급등락)")
    _scheduler(context, lambda _: JobResult(row_count=3, notes=notes)).run_job("sample")
    (run,) = _runs(session)
    assert (run.status, run.row_count, run.error_kind) == (RunStatus.SUCCESS, 3, None)
    assert run.error_message == "알림 실패: telegram(급등락)\n알림 실패: discord(급등락)"


def test_run_job_notes_follow_failed_targets_on_next_line(
    context: JobContext, session: Session
) -> None:
    result = JobResult(
        failed_targets=("KR:005930", "US:AAPL"),
        error_kind=ErrorKind.TEMPORARY,
        notes=("알림 실패: telegram(급등락)",),
    )
    _scheduler(context, lambda _: result).run_job("sample")
    (run,) = _runs(session)
    assert (run.status, run.error_kind) == (RunStatus.FAILED, ErrorKind.TEMPORARY)
    assert run.error_message == "실패한 대상: KR:005930, US:AAPL\n알림 실패: telegram(급등락)"
    assert queries.failed_targets(run) == {"KR:005930", "US:AAPL"}  # 첫 줄만 읽는다


def test_run_job_format_changed_exception_sends_alert(
    context: JobContext, session: Session, notifier: _FakeNotifier
) -> None:
    def boom(_: JobContext) -> JobResult:
        raise FormatChangedError("kiwoom", "daily_bars", "종가 없음", raw_response="원본")

    _scheduler(context, boom).run_job("sample")

    (message,) = notifier.sent
    lines = [line for section in message.sections for line in section.lines]
    text = "\n".join([message.title, *lines])
    assert "kiwoom" in text and "시험 작업" in text and "종가 없음" in text
    (run,) = _runs(session)
    assert (run.status, run.error_kind) == (RunStatus.FAILED, ErrorKind.FORMAT_CHANGED)
    assert "종가 없음" in run.error_message and "알림 실패" not in run.error_message


def test_run_job_format_changes_in_result_send_alert(
    monkeypatch: pytest.MonkeyPatch, context: JobContext, session: Session
) -> None:
    seen: list[tuple[str, tuple[FormatChange, ...]]] = []

    def send(
        _context: JobContext, label: str, changes: tuple[FormatChange, ...], now: dt.datetime
    ) -> tuple[str, ...]:
        assert now.tzinfo is not None
        seen.append((label, changes))
        return ("알림 실패: discord(형식 변경)",)

    monkeypatch.setattr(alerts, "send_format_changes", send)
    changes = (FormatChange("kiwoom", "종가 없음"), FormatChange("dart", "목록 없음"))
    # 다른 어댑터가 대신 받아 성공한 경우다. 작업이 모은 문구 뒤에 형식 변경 알림의 문구가 온다
    result = JobResult(
        row_count=4,
        error_kind=ErrorKind.FORMAT_CHANGED,
        raw_response="원본",
        format_changes=changes,
        notes=("알림 실패: telegram(급등락)",),
    )
    _scheduler(context, lambda _: result).run_job("sample")

    assert seen == [("시험 작업", changes)]
    (run,) = _runs(session)
    assert (run.status, run.row_count, run.raw_response) == (RunStatus.SUCCESS, 4, "원본")
    assert run.error_message == "알림 실패: telegram(급등락)\n알림 실패: discord(형식 변경)"


def test_run_job_without_format_changes_sends_no_alert(
    context: JobContext, session: Session, notifier: _FakeNotifier
) -> None:
    def boom(_: JobContext) -> JobResult:
        raise AuthError("kiwoom", "daily_bars", "키 만료")

    scheduler = _scheduler(context, boom)
    scheduler.run_job("sample")
    scheduler = _scheduler(context, lambda _: JobResult(failed_targets=("KR:005930",)))
    scheduler.run_job("sample")
    assert notifier.sent == []
    assert [run.status for run in _runs(session)] == [RunStatus.FAILED, RunStatus.FAILED]


@pytest.mark.parametrize(
    ("error", "note"),
    [
        (TemporaryError("telegram", "send", "서버 오류"), "알림 실패: telegram(형식 변경)"),
        (RuntimeError("알림 조립 오류"), "알림 실패: 내부 오류"),
    ],
)
def test_run_job_format_change_alert_failure_does_not_block_recording(
    context: JobContext, session: Session, notifier: _FakeNotifier, error: Exception, note: str
) -> None:
    notifier.error = error

    def boom(_: JobContext) -> JobResult:
        raise FormatChangedError("kiwoom", "daily_bars", "종가 없음", raw_response="원본")

    assert _scheduler(context, boom).run_job("sample") is True
    (run,) = _runs(session)
    assert (run.status, run.error_kind, run.adapter, run.raw_response) == (
        RunStatus.FAILED,
        ErrorKind.FORMAT_CHANGED,
        "kiwoom",
        "원본",
    )
    first, second = run.error_message.split("\n")
    assert "종가 없음" in first and second == note


def test_cleanup_without_retention_deletes_nothing(context: JobContext, session: Session) -> None:
    _add_run(session, RunStatus.SUCCESS, dt.datetime(2020, 1, 1, tzinfo=dt.UTC))
    assert cleanup(context) == JobResult()
    assert len(_runs(session)) == 1


def test_cleanup_with_retention_deletes_old_runs(context: JobContext, session: Session) -> None:
    now = dt.datetime.now(dt.UTC)
    _add_run(session, RunStatus.SUCCESS, now - dt.timedelta(days=31))
    _add_run(session, RunStatus.SUCCESS, now - dt.timedelta(days=29))
    settings.put(session, "retention.collect_run_days", 30)
    session.commit()
    assert cleanup(context) == JobResult(row_count=1)
    (kept,) = _runs(session)
    assert kept.started_at > now - dt.timedelta(days=30)


def test_delete_old_runs_uses_given_now(session: Session) -> None:
    _add_run(session, RunStatus.SUCCESS, dt.datetime(2026, 1, 1, tzinfo=dt.UTC))
    assert delete_old_runs(session, 7, dt.datetime(2026, 1, 8, tzinfo=dt.UTC)) == 0
    assert delete_old_runs(session, 7, dt.datetime(2026, 1, 8, 0, 0, 1, tzinfo=dt.UTC)) == 1


def test_missed_jobs_without_success_is_missed(context: JobContext, session: Session) -> None:
    scheduler = _scheduler(context, lambda _: JobResult())
    now = dt.datetime(2026, 1, 2, 12, 0, tzinfo=KST)
    assert scheduler.missed_jobs(now) == ["sample"]
    _add_run(session, RunStatus.FAILED, dt.datetime(2026, 1, 2, 4, 0, 5, tzinfo=KST))
    assert scheduler.missed_jobs(now) == ["sample"]  # 실패는 성공으로 치지 않는다


def test_missed_jobs_compares_next_due_time(context: JobContext, session: Session) -> None:
    scheduler = _scheduler(context, lambda _: JobResult())
    _add_run(session, RunStatus.SUCCESS, dt.datetime(2026, 1, 2, 4, 0, 5, tzinfo=KST))
    assert scheduler.missed_jobs(dt.datetime(2026, 1, 3, 3, 59, tzinfo=KST)) == []
    assert scheduler.missed_jobs(dt.datetime(2026, 1, 3, 4, 0, tzinfo=KST)) == ["sample"]


def test_missed_jobs_weekday_schedule_skips_the_weekend(
    context: JobContext, session: Session
) -> None:
    job = Job("sample", "시험 작업", lambda _: JobResult(), Schedule(dt.time(18, 0), "mon-fri"))
    scheduler = Scheduler(context, [job])
    # 2026-01-02는 금요일이다. 다음 예정 시각은 월요일 18:00이다
    _add_run(session, RunStatus.SUCCESS, dt.datetime(2026, 1, 2, 18, 0, 5, tzinfo=KST))
    assert scheduler.missed_jobs(dt.datetime(2026, 1, 3, 19, 0, tzinfo=KST)) == []  # 토요일
    assert scheduler.missed_jobs(dt.datetime(2026, 1, 4, 19, 0, tzinfo=KST)) == []  # 일요일
    assert scheduler.missed_jobs(dt.datetime(2026, 1, 5, 17, 59, tzinfo=KST)) == []
    assert scheduler.missed_jobs(dt.datetime(2026, 1, 5, 18, 0, tzinfo=KST)) == ["sample"]


def _fire_times(schedule: Schedule, start: dt.datetime, count: int) -> list[str]:
    """`start` 뒤의 실행 시각 `count`개. 한국시간 `요일 시:분`으로 적는다."""
    trigger, fired, previous = schedule.trigger(), [], None
    now = start
    for _ in range(count):
        previous = trigger.get_next_fire_time(previous, now)
        assert previous is not None
        fired.append(f"{previous.astimezone(KST):%a %H:%M}")
        now = previous + dt.timedelta(seconds=1)
    return fired


def test_schedule_single_time_keeps_label_and_trigger() -> None:
    schedule = Schedule(dt.time(18, 0), "mon-fri")
    assert schedule.times == (dt.time(18, 0),)
    assert schedule.label() == "mon-fri 18:00"
    assert DAILY_4AM.label() == "매일 04:00"
    # 2026-01-02는 금요일이다
    start = dt.datetime(2026, 1, 2, 12, 0, tzinfo=KST)
    assert _fire_times(schedule, start, 2) == ["Fri 18:00", "Mon 18:00"]


def test_schedule_several_times_fire_at_each_time() -> None:
    schedule = Schedule((dt.time(19, 0), dt.time(7, 0), dt.time(23, 0)))  # 순서는 상관없다
    assert schedule.times == (dt.time(7, 0), dt.time(19, 0), dt.time(23, 0))
    assert schedule.label() == "매일 07:00, 19:00, 23:00"
    start = dt.datetime(2026, 1, 2, 12, 0, tzinfo=KST)
    assert _fire_times(schedule, start, 4) == ["Fri 19:00", "Fri 23:00", "Sat 07:00", "Sat 19:00"]


def test_schedule_half_hourly_weekdays_stops_at_last_time() -> None:
    schedule = Schedule(every_30_minutes(7, 20), "mon-fri")
    assert len(schedule.times) == 27
    assert (schedule.times[0], schedule.times[-1]) == (dt.time(7, 0), dt.time(20, 0))
    assert schedule.label() == "mon-fri 07:00~20:00 30분 간격"
    start = dt.datetime(2026, 1, 2, 19, 10, tzinfo=KST)  # 금요일
    # 20:30은 없다. 주말을 건너 월요일 07:00으로 간다
    assert _fire_times(schedule, start, 4) == ["Fri 19:30", "Fri 20:00", "Mon 07:00", "Mon 07:30"]


def test_missed_jobs_frequent_schedule_is_listed_once(
    context: JobContext, session: Session
) -> None:
    calls: list[str] = []

    def func(_: JobContext) -> JobResult:
        calls.append("run")
        return JobResult()

    job = Job("sample", "시험 작업", func, Schedule(every_30_minutes(7, 20), "mon-fri"))
    scheduler = Scheduler(context, [job])
    _add_run(session, RunStatus.SUCCESS, dt.datetime(2026, 1, 2, 9, 0, 5, tzinfo=KST))  # 금요일
    assert scheduler.missed_jobs(dt.datetime(2026, 1, 2, 9, 29, tzinfo=KST)) == []
    # 예정 시각을 여러 번(금요일 9:30~20:00, 월요일 아침) 놓쳐도 한 번만 꼽는다
    now = dt.datetime(2026, 1, 5, 8, 10, tzinfo=KST)
    assert scheduler.missed_jobs(now) == ["sample"]
    for name in scheduler.missed_jobs(now):
        scheduler.run_now(name)
    assert calls == ["run"]
    # 금요일 20:00에 성공했으면 주말에는 놓친 것이 없다
    _add_run(session, RunStatus.SUCCESS, dt.datetime(2026, 1, 9, 20, 0, 5, tzinfo=KST))
    assert scheduler.missed_jobs(dt.datetime(2026, 1, 11, 12, 0, tzinfo=KST)) == []


def test_fail_stale_runs_marks_running_as_failed(session: Session) -> None:
    started = dt.datetime(2026, 1, 2, tzinfo=dt.UTC)
    _add_run(session, RunStatus.RUNNING, started)
    _add_run(session, RunStatus.SUCCESS, started)
    now = dt.datetime(2026, 1, 3, tzinfo=dt.UTC)
    assert fail_stale_runs(session, now) == 1
    session.commit()
    stale, done = _runs(session)
    assert (stale.status, stale.error_kind, stale.error_message, stale.finished_at) == (
        RunStatus.FAILED,
        ErrorKind.UNEXPECTED,
        STALE_RUN_MESSAGE,
        now,
    )
    assert done.status == RunStatus.SUCCESS


def test_job_table_has_collect_jobs_and_daily_cleanup() -> None:
    assert [(job.name, job.label, job.schedule) for job in JOBS] == [
        ("collect_kr", "국내 수집", Schedule(dt.time(18, 0), "mon-fri")),
        ("collect_us", "미국 수집", Schedule(dt.time(7, 30), "tue-sat")),
        ("disclosures_kr", "국내 공시", Schedule(every_30_minutes(7, 20), "mon-fri")),
        (
            "disclosures_us",
            "미국 공시",
            Schedule((dt.time(7, 0), dt.time(19, 0), dt.time(23, 0))),
        ),
        ("financials", "재무", Schedule(dt.time(9, 0), "sat")),
        ("macro", "거시지표", Schedule((dt.time(7, 30), dt.time(18, 0)))),
        ("events", "이벤트", Schedule(dt.time(7, 0))),
        ("news", "뉴스", Schedule((dt.time(7, 0), dt.time(12, 0), dt.time(18, 0)))),
        ("briefing_kr", "국장 뉴스 요약", Schedule(dt.time(19, 0), "mon-fri")),
        ("briefing_us", "미장 뉴스 요약", Schedule(dt.time(8, 0), "tue-sat")),
        ("cleanup", "이력·뉴스 정리", DAILY_4AM),
    ]


# --- 뉴스, 뉴스 요약 ---


def test_news_and_briefing_jobs_fire_on_schedule() -> None:
    schedules = {job.name: job.schedule for job in JOBS}
    assert schedules["news"].label() == "매일 07:00, 12:00, 18:00"
    assert schedules["briefing_kr"].label() == "mon-fri 19:00"
    assert schedules["briefing_us"].label() == "tue-sat 08:00"
    friday = dt.datetime(2026, 1, 2, 12, 30, tzinfo=KST)
    # 뉴스는 주말에도 받는다. 요약은 그 시장의 수집(국내 18:00, 미국 07:30)과 뉴스 수집 뒤다
    assert _fire_times(schedules["news"], friday, 3) == ["Fri 18:00", "Sat 07:00", "Sat 12:00"]
    assert _fire_times(schedules["briefing_kr"], friday, 2) == ["Fri 19:00", "Mon 19:00"]
    assert _fire_times(schedules["briefing_us"], friday, 2) == ["Sat 08:00", "Tue 08:00"]


def test_briefing_job_names_match_briefing_module() -> None:
    # 요약이 기준 시각(마지막 성공 실행)을 이 이름으로 찾는다
    funcs = {job.name: job.func for job in JOBS}
    assert funcs[briefing.BRIEFING_JOBS[Market.KR]] is briefing_kr
    assert funcs[briefing.BRIEFING_JOBS[Market.US]] is briefing_us


def test_news_job_collects_with_aware_now(
    monkeypatch: pytest.MonkeyPatch, context: JobContext
) -> None:
    seen: list[dt.datetime] = []

    def collect(_context: JobContext, now: dt.datetime) -> JobResult:
        seen.append(now)
        return JobResult(row_count=7, adapters=("naver", "finnhub"))

    monkeypatch.setattr(news, "collect", collect)
    assert collect_news(context) == JobResult(row_count=7, adapters=("naver", "finnhub"))
    assert len(seen) == 1 and seen[0].utcoffset() == dt.timedelta(0)


class _FakeWriter:
    """`gemini` 이름으로 등록하는 가짜 문장 어댑터. 받은 글을 적어 두고 정해 둔 대로 답한다."""

    name = "gemini"
    model = "gemini-helium"

    def __init__(self, reply: str = "", error: Exception | None = None) -> None:
        self.reply, self.error = reply, error
        self.prompts: list[str] = []
        self.configured = True

    def available(self) -> bool:
        return self.configured

    def check(self) -> None:
        return None

    def write(self, prompt: str, *, system: str | None = None, schema: object = None) -> str:
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        return self.reply


def _register_writer(
    monkeypatch: pytest.MonkeyPatch, config: Config, writer: _FakeWriter
) -> _FakeNotifier:
    """가짜 문장 어댑터와 알림 채널(telegram)을 등록하고 알림 채널을 돌려준다."""
    notifier = _FakeNotifier("telegram")
    monkeypatch.setattr(
        routing, "ADAPTER_FACTORIES", [lambda _config: writer, lambda _config: notifier]
    )
    routing.register_adapters(config)
    return notifier


def _add_watch_news(session: Session, market: Market, code: str, name: str) -> Symbol:
    """관심종목(주식) 하나와 방금 게시된 뉴스 한 건."""
    currency = "KRW" if market == Market.KR else "USD"
    symbol = Symbol(
        market=market, code=code, name=name, kind=SymbolKind.STOCK, currency=currency, is_watch=True
    )
    session.add(symbol)
    session.flush()
    _add_news(session, symbol.id, dt.datetime.now(dt.UTC) - dt.timedelta(hours=1))
    return symbol


def _add_news(session: Session, symbol_id: int, published_at: dt.datetime, key: str = "a") -> None:
    session.add(
        News(
            symbol_id=symbol_id,
            url=f"https://example.com/{key}",
            title=f"기사 {key}",
            publisher="example.com",
            published_at=published_at,
            snippet="",
            collected_at=published_at,
        )
    )
    session.commit()


def _briefing_scheduler(context: JobContext) -> Scheduler:
    return Scheduler(context, [job for job in JOBS if job.name.startswith("briefing_")])


def test_briefing_jobs_summarize_own_market_and_record_success(
    monkeypatch: pytest.MonkeyPatch, context: JobContext, session: Session
) -> None:
    _add_watch_news(session, Market.KR, "005930", "삼성전자")
    _add_watch_news(session, Market.US, "AAPL", "Apple Inc.")
    stocks = [
        {"code": "005930", "summary": "국장 요약이다.", "sentiment": "positive"},
        {"code": "AAPL", "summary": "미장 요약이다.", "sentiment": "negative"},
    ]
    writer = _FakeWriter(json.dumps({"stocks": stocks}, ensure_ascii=False))
    _register_writer(monkeypatch, context.config, writer)
    scheduler = _briefing_scheduler(context)

    scheduler.run_job("briefing_kr")
    scheduler.run_job("briefing_us")

    # 시장마다 그 시장의 종목만 보낸다. 다른 시장의 답은 버리고 사유를 이력에 적는다
    kr_prompt, us_prompt = writer.prompts
    assert "삼성전자 (005930)" in kr_prompt and "AAPL" not in kr_prompt
    assert "Apple Inc. (AAPL)" in us_prompt and "005930" not in us_prompt
    kr, us = _runs(session)
    assert (kr.job, kr.status, kr.row_count, kr.adapter) == (
        "briefing_kr",
        RunStatus.SUCCESS,
        1,
        "gemini",
    )
    assert (us.job, us.status, us.row_count, us.error_kind) == (
        "briefing_us",
        RunStatus.SUCCESS,
        1,
        None,
    )
    assert kr.error_message == "AI 요약 버림: AAPL(보내지 않은 코드)"
    summaries = session.execute(select(NewsSummary.summary, NewsSummary.sentiment)).all()
    assert sorted(summaries) == [("국장 요약이다.", "positive"), ("미장 요약이다.", "negative")]


def test_briefing_job_without_configured_writer_is_skipped_as_success(
    monkeypatch: pytest.MonkeyPatch, context: JobContext, session: Session
) -> None:
    _add_watch_news(session, Market.KR, "005930", "삼성전자")
    writer = _FakeWriter()
    writer.configured = False  # 키가 없는 상태
    _register_writer(monkeypatch, context.config, writer)

    _briefing_scheduler(context).run_job("briefing_kr")

    (run,) = _runs(session)
    assert (run.status, run.row_count, run.adapter, run.error_kind) == (
        RunStatus.SUCCESS,
        0,
        None,
        None,
    )
    assert writer.prompts == []


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (AuthError("gemini", "write", "키가 틀림"), ErrorKind.AUTH),
        (NotSupportedError("gemini", "write", "없는 모델"), ErrorKind.NOT_SUPPORTED),
        (TemporaryError("gemini", "write", "시간 초과"), ErrorKind.TEMPORARY),
        (
            FormatChangedError("gemini", "write", "본문 모양이 다름", raw_response="원본"),
            ErrorKind.FORMAT_CHANGED,
        ),
    ],
)
def test_briefing_job_ai_failure_is_recorded_with_its_kind(
    monkeypatch: pytest.MonkeyPatch,
    context: JobContext,
    session: Session,
    error: Exception,
    kind: ErrorKind,
) -> None:
    _add_watch_news(session, Market.KR, "005930", "삼성전자")
    notifier = _register_writer(monkeypatch, context.config, _FakeWriter(error=error))

    _briefing_scheduler(context).run_job("briefing_kr")

    (run,) = _runs(session)
    assert (run.status, run.error_kind, run.adapter, run.row_count) == (
        RunStatus.FAILED,
        kind,
        "gemini",
        0,
    )
    # 둘째 줄에 어댑터가 만든 원인이 남아 화면에서 왜 실패했는지 볼 수 있다
    assert run.error_message == f"실패한 대상: gemini\nAI 요약 실패: {error.cause}"
    assert session.scalars(select(NewsSummary)).all() == []
    # 형식 변경일 때만 알린다. 그때는 원본 응답도 이력에 남는다
    if kind == ErrorKind.FORMAT_CHANGED:
        (message,) = notifier.sent
        lines = [line for section in message.sections for line in section.lines]
        text = "\n".join([message.title, *lines])
        assert "gemini" in text and "국장 뉴스 요약" in text and "본문 모양이 다름" in text
        assert run.raw_response == "원본"
    else:
        assert notifier.sent == []
        assert run.raw_response is None


def test_briefing_job_reply_without_stocks_is_format_changed(
    monkeypatch: pytest.MonkeyPatch, context: JobContext, session: Session
) -> None:
    _add_watch_news(session, Market.US, "AAPL", "Apple Inc.")
    notifier = _register_writer(monkeypatch, context.config, _FakeWriter('{"items": []}'))

    _briefing_scheduler(context).run_job("briefing_us")

    (run,) = _runs(session)
    assert (run.status, run.error_kind, run.raw_response) == (
        RunStatus.FAILED,
        ErrorKind.FORMAT_CHANGED,
        '{"items": []}',
    )
    assert len(notifier.sent) == 1


def test_briefing_job_failed_run_keeps_news_for_next_run(
    monkeypatch: pytest.MonkeyPatch, context: JobContext, session: Session
) -> None:
    # 실패한 실행은 기준 시각을 옮기지 않는다. 다음 실행이 같은 뉴스를 다시 보낸다
    _add_watch_news(session, Market.KR, "005930", "삼성전자")
    writer = _FakeWriter(error=TemporaryError("gemini", "write", "시간 초과"))
    _register_writer(monkeypatch, context.config, writer)
    scheduler = _briefing_scheduler(context)
    scheduler.run_job("briefing_kr")
    writer.error = None
    stocks = [{"code": "005930", "summary": "요약이다.", "sentiment": "neutral"}]
    writer.reply = json.dumps({"stocks": stocks}, ensure_ascii=False)
    scheduler.run_job("briefing_kr")
    scheduler.run_job("briefing_kr")  # 성공한 뒤에는 새 뉴스가 없어 부르지 않는다

    assert len(writer.prompts) == 2 and writer.prompts[0] == writer.prompts[1]
    assert [(run.status, run.row_count) for run in _runs(session)] == [
        (RunStatus.FAILED, 0),
        (RunStatus.SUCCESS, 1),
        (RunStatus.SUCCESS, 0),
    ]


def test_slow_briefing_does_not_block_other_jobs(
    monkeypatch: pytest.MonkeyPatch, context: JobContext, session: Session
) -> None:
    # AI 호출은 최대 180초다. 그동안 잠금은 그 작업에만 걸리고 DB 세션은 열려 있지 않다
    _add_watch_news(session, Market.KR, "005930", "삼성전자")
    started, release = threading.Event(), threading.Event()

    class _SlowWriter(_FakeWriter):
        def write(self, prompt: str, *, system: str | None = None, schema: object = None) -> str:
            started.set()
            release.wait(timeout=5)
            return '{"stocks": []}'

    _register_writer(monkeypatch, context.config, _SlowWriter())
    jobs = [job for job in JOBS if job.name in ("briefing_kr", "cleanup")]
    scheduler = Scheduler(context, jobs)
    thread = threading.Thread(target=scheduler.run_job, args=("briefing_kr",))
    thread.start()
    try:
        assert started.wait(timeout=5)
        assert scheduler.running_jobs() == ["briefing_kr"]
        assert scheduler.run_job("cleanup") is True  # DB에 쓰는 다른 작업이 바로 끝난다
    finally:
        release.set()
        thread.join(timeout=5)
    assert [(run.job, run.status) for run in _runs(session)] == [
        ("briefing_kr", RunStatus.SUCCESS),
        ("cleanup", RunStatus.SUCCESS),
    ]


def test_start_makes_up_missed_news_and_briefing_runs(
    monkeypatch: pytest.MonkeyPatch, context: JobContext, session: Session
) -> None:
    # 등록된 어댑터가 없어 외부를 부르지 않는다. 처음 시작하면 세 작업이 한 번씩 실행된다
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", [])
    routing.register_adapters(context.config)
    names = ("news", "briefing_kr", "briefing_us")
    scheduler = Scheduler(context, [job for job in JOBS if job.name in names])
    assert scheduler.missed_jobs(dt.datetime.now(dt.UTC)) == list(names)
    scheduler.start(dt.datetime.now(dt.UTC))
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(_done_runs(session)) < 3:
            time.sleep(0.05)
    finally:
        scheduler.shutdown(wait_seconds=5)
    assert sorted(_done_runs(session)) == [(name, RunStatus.SUCCESS) for name in sorted(names)]


# --- 뉴스 정리 ---


def test_delete_old_news_uses_published_at_boundary(session: Session) -> None:
    symbol = _add_watch_news(session, Market.KR, "005930", "삼성전자")
    now = dt.datetime(2026, 12, 30, tzinfo=dt.UTC)
    _add_news(session, symbol.id, now - dt.timedelta(days=90), key="경계")
    assert delete_old_news(session, 90, now) == 0  # 꼭 90일 된 것은 남긴다
    assert delete_old_news(session, 90, now + dt.timedelta(seconds=1)) == 1
    assert session.scalars(select(News.title)).all() == ["기사 a"]


def test_cleanup_deletes_old_news_and_keeps_summaries(
    context: JobContext, session: Session
) -> None:
    symbol = _add_watch_news(session, Market.KR, "005930", "삼성전자")
    now = dt.datetime.now(dt.UTC)
    _add_news(session, symbol.id, now - dt.timedelta(days=91), key="지난")
    _add_news(session, symbol.id, now - dt.timedelta(days=89), key="남는")
    old_day = (now - dt.timedelta(days=200)).date()
    session.add(
        NewsSummary(
            symbol_id=symbol.id, date=old_day, summary="요약", sentiment="neutral", model="m"
        )
    )
    _add_run(session, RunStatus.SUCCESS, now - dt.timedelta(days=200))

    # 기본값: 뉴스는 90일, 수집 이력은 지우지 않는다. 건수는 지운 뉴스의 수다
    assert cleanup(context) == JobResult(row_count=1)
    session.expire_all()
    assert sorted(session.scalars(select(News.title))) == ["기사 a", "기사 남는"]
    assert session.scalars(select(NewsSummary.date)).all() == [old_day]  # 요약은 지우지 않는다
    assert len(_runs(session)) == 1


def test_cleanup_without_news_retention_keeps_news(context: JobContext, session: Session) -> None:
    symbol = _add_watch_news(session, Market.KR, "005930", "삼성전자")
    now = dt.datetime.now(dt.UTC)
    _add_news(session, symbol.id, now - dt.timedelta(days=400), key="오래된")
    _add_run(session, RunStatus.SUCCESS, now - dt.timedelta(days=31))
    settings.put(session, "retention.news_days", None)
    settings.put(session, "retention.collect_run_days", 30)
    session.commit()

    # 뉴스는 남기고 수집 이력만 지운다. 두 보관 기간은 서로 상관없다
    assert cleanup(context) == JobResult(row_count=1)
    assert session.scalar(select(func.count()).select_from(News)) == 2
    assert _runs(session) == []


def test_macro_and_events_jobs_run_daily_and_missed_runs_are_made_up(
    context: JobContext, session: Session
) -> None:
    jobs = [job for job in JOBS if job.name in ("macro", "events")]
    assert [job.schedule.label() for job in jobs] == ["매일 07:30, 18:00", "매일 07:00"]
    scheduler = Scheduler(context, jobs)
    monday = dt.datetime(2027, 1, 4, 7, 40, tzinfo=KST)
    assert scheduler.missed_jobs(monday) == ["macro", "events"]  # 성공한 적이 없다

    for job in jobs:
        session.add(CollectRun(job=job.name, started_at=monday, status=RunStatus.SUCCESS))
    session.commit()
    assert scheduler.missed_jobs(monday.replace(hour=17, minute=59)) == []
    assert scheduler.missed_jobs(monday.replace(hour=18, minute=0)) == ["macro"]
    # 주말에도 실행한다. 다음 날 07:00이 지나면 이벤트도 놓친 것이다
    assert scheduler.missed_jobs(monday.replace(day=5, hour=6, minute=59)) == ["macro"]
    assert scheduler.missed_jobs(monday.replace(day=5, hour=7, minute=0)) == ["macro", "events"]
    saturday = dt.datetime(2027, 1, 9, 7, 31, tzinfo=KST)
    for job in jobs:
        session.add(CollectRun(job=job.name, started_at=saturday, status=RunStatus.SUCCESS))
    session.commit()
    assert scheduler.missed_jobs(saturday.replace(day=10, hour=7, minute=29)) == ["macro", "events"]
    assert scheduler.missed_jobs(saturday.replace(hour=17, minute=59)) == []


def test_start_makes_up_missed_macro_and_events_runs(
    monkeypatch: pytest.MonkeyPatch, context: JobContext, session: Session
) -> None:
    # 등록된 어댑터가 없어 외부를 부르지 않는다. 지표가 없고 규칙 이벤트만 계산된다
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", [])
    routing.register_adapters(context.config)
    settings.put(session, "event.releases", [])
    session.commit()
    scheduler = Scheduler(context, [job for job in JOBS if job.name in ("macro", "events")])
    scheduler.start(dt.datetime.now(dt.UTC))
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(_done_runs(session)) < 2:
            time.sleep(0.05)
    finally:
        scheduler.shutdown(wait_seconds=5)
    assert sorted(_done_runs(session)) == [
        ("events", RunStatus.SUCCESS),
        ("macro", RunStatus.SUCCESS),
    ]


def _done_runs(session: Session) -> list[tuple[str, str]]:
    return [(run.job, run.status) for run in _runs(session) if run.finished_at is not None]


def test_start_registers_jobs_and_runs_missed(context: JobContext, session: Session) -> None:
    done = threading.Event()

    def quick(_: JobContext) -> JobResult:
        done.set()
        return JobResult()

    scheduler = _scheduler(context, quick)
    scheduler.start(dt.datetime.now(dt.UTC))
    try:
        assert scheduler.running
        assert done.wait(timeout=5)  # 성공한 적이 없어 놓친 것으로 보고 바로 실행한다
    finally:
        scheduler.shutdown(wait_seconds=5)
    assert not scheduler.running
    assert [run.status for run in _runs(session)] == [RunStatus.SUCCESS]
