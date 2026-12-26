import datetime as dt
import threading

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.config import Config
from alpha_desk.db import create_session_factory
from alpha_desk.domain import AuthError, ErrorKind, FormatChangedError, RunStatus
from alpha_desk.models import CollectRun
from alpha_desk.scheduler import (
    JOBS,
    KST,
    STALE_RUN_MESSAGE,
    Job,
    JobContext,
    JobResult,
    Schedule,
    Scheduler,
    cleanup,
    delete_old_runs,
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
        ("cleanup", "수집 이력 정리", DAILY_4AM),
    ]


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
