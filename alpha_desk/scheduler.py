"""작업 실행 틀과 스케줄러. 전체 구조 명세(DG03) 2절·5.1절·5.4절을 따른다."""

import datetime as dt
import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.collectors import JobContext, JobResult, flows, merge_results, prices
from alpha_desk.domain import AdapterError, ErrorKind, FormatChangedError, Market, RunStatus
from alpha_desk.models import CollectRun

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
SHUTDOWN_WAIT_SECONDS = 30
STALE_RUN_MESSAGE = "이전 실행이 중단됨"


@dataclass(frozen=True)
class Schedule:
    """한국시간 기준 일정."""

    time: dt.time
    days: str = "mon-sun"  # cron의 요일 표현 (예: "mon-fri")

    def label(self) -> str:
        days = "매일" if self.days == "mon-sun" else self.days
        return f"{days} {self.time:%H:%M}"

    def trigger(self) -> CronTrigger:
        return CronTrigger(
            day_of_week=self.days, hour=self.time.hour, minute=self.time.minute, timezone=KST
        )


@dataclass(frozen=True)
class Job:
    name: str
    label: str
    func: Callable[[JobContext], JobResult]
    schedule: Schedule


def delete_old_runs(session: Session, days: int, now: dt.datetime) -> int:
    """시작한 지 `days`일이 지난 수집 이력을 지우고 지운 건수를 돌려준다."""
    result = session.execute(
        delete(CollectRun).where(CollectRun.started_at < now - dt.timedelta(days=days))
    )
    return result.rowcount


def cleanup(context: JobContext) -> JobResult:
    """수집 이력 정리. 보관 일수가 설정되지 않았으면 지우지 않는다."""
    with context.session_factory() as session:
        days = settings.get(session, "retention.collect_run_days")
        if days is None:
            return JobResult()
        deleted = delete_old_runs(session, days, dt.datetime.now(dt.UTC))
        session.commit()
    return JobResult(row_count=deleted)


def collect_kr(context: JobContext) -> JobResult:
    """국내 수집. 단계를 차례로 실행하고 결과를 합친다."""
    today = dt.datetime.now(KST).date()
    return merge_results(prices.collect(context, Market.KR, today), flows.collect(context, today))


def collect_us(context: JobContext) -> JobResult:
    """미국 수집. 한국시간 아침에 실행하므로 요청 종료일은 한국시간 오늘이면 충분하다."""
    today = dt.datetime.now(KST).date()
    return merge_results(prices.collect(context, Market.US, today))


JOBS: tuple[Job, ...] = (
    Job("collect_kr", "국내 수집", collect_kr, Schedule(dt.time(18, 0), "mon-fri")),
    Job("collect_us", "미국 수집", collect_us, Schedule(dt.time(7, 30), "tue-sat")),
    Job("cleanup", "수집 이력 정리", cleanup, Schedule(dt.time(4, 0))),
)


def fail_stale_runs(session: Session, now: dt.datetime) -> int:
    """프로세스가 꺼져 `running`으로 남은 이력을 실패로 바꾼다. 커밋은 부르는 쪽에서 한다."""
    result = session.execute(
        update(CollectRun)
        .where(CollectRun.status == RunStatus.RUNNING)
        .values(
            status=RunStatus.FAILED,
            finished_at=now,
            error_kind=ErrorKind.UNEXPECTED,
            error_message=STALE_RUN_MESSAGE,
        )
    )
    return result.rowcount


class Scheduler:
    """작업 표의 작업을 일정대로, 또는 요청받은 즉시 실행하고 수집 이력을 남긴다."""

    def __init__(self, context: JobContext, jobs: Sequence[Job] = JOBS) -> None:
        self._context = context
        self.jobs: dict[str, Job] = {job.name: job for job in jobs}
        # 같은 작업의 동시 실행을 막는 프로세스 안의 잠금
        self._locks: dict[str, threading.Lock] = {name: threading.Lock() for name in self.jobs}
        # 밀린 실행은 한 번으로 합치고, 늦었더라도 건너뛰지 않는다
        self._scheduler = BackgroundScheduler(
            timezone=KST,
            job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": None},
        )

    @property
    def running(self) -> bool:
        return self._scheduler.running

    def running_jobs(self) -> list[str]:
        return [name for name, lock in self._locks.items() if lock.locked()]

    def run_job(self, name: str) -> bool:
        """작업을 실행하고 수집 이력에 기록한다. 이미 실행 중이면 실행하지 않고 False를 돌려준다."""
        job = self._job(name)
        lock = self._locks[name]
        if not lock.acquire(blocking=False):
            logger.info("작업 %s: 이미 실행 중이라 건너뜀", name)
            return False
        try:
            run_id = self._record_start(name)
            try:
                result = job.func(self._context)
            except Exception as exc:  # 작업 실행 틀은 모든 예외를 이력에 남기고 삼킨다
                logger.exception("작업 %s 실패", name)
                kind = exc.kind if isinstance(exc, AdapterError) else ErrorKind.UNEXPECTED
                self._record_finish(
                    run_id,
                    RunStatus.FAILED,
                    adapter=exc.adapter if isinstance(exc, AdapterError) else None,
                    error_kind=kind,
                    error_message=str(exc) or repr(exc),
                    raw_response=exc.raw_response if isinstance(exc, FormatChangedError) else None,
                )
            else:
                adapter = ", ".join(result.adapters) or None
                if result.failed_targets:
                    message = "실패한 대상: " + ", ".join(result.failed_targets)
                    logger.warning("작업 %s: %s", name, message)
                    self._record_finish(
                        run_id,
                        RunStatus.FAILED,
                        row_count=result.row_count,
                        adapter=adapter,
                        error_kind=result.error_kind,
                        error_message=message,
                        raw_response=result.raw_response,
                    )
                else:
                    logger.info("작업 %s 성공: %d건", name, result.row_count)
                    # 다른 어댑터가 대신 받아 성공했어도 형식 변경의 흔적은 이력에 남긴다
                    self._record_finish(
                        run_id,
                        RunStatus.SUCCESS,
                        row_count=result.row_count,
                        adapter=adapter,
                        error_kind=result.error_kind,
                        raw_response=result.raw_response,
                    )
        finally:
            lock.release()
        return True

    def run_now(self, name: str) -> None:
        """즉시 실행한다. 스케줄러가 켜져 있으면 백그라운드에 맡기고, 아니면 그 자리에서 한다."""
        self._job(name)
        if self.running:
            self._scheduler.add_job(
                self.run_job, args=[name], id=f"{name}:now", replace_existing=True
            )
        else:
            self.run_job(name)

    def missed_jobs(self, now: dt.datetime) -> list[str]:
        """마지막 성공 뒤로 예정 시각이 지난 작업. 성공한 적이 없으면 놓친 것으로 본다."""
        missed = []
        with self._context.session_factory() as session:
            for name, job in self.jobs.items():
                last_success = session.scalar(
                    select(func.max(CollectRun.started_at)).where(
                        CollectRun.job == name, CollectRun.status == RunStatus.SUCCESS
                    )
                )
                if last_success is None:
                    missed.append(name)
                    continue
                next_due = job.schedule.trigger().get_next_fire_time(None, last_success)
                if next_due is not None and next_due <= now:
                    missed.append(name)
        return missed

    def start(self, now: dt.datetime) -> None:
        """작업을 일정대로 등록하고, 놓친 작업을 백그라운드에서 실행한다."""
        for name, job in self.jobs.items():
            self._scheduler.add_job(self.run_job, job.schedule.trigger(), args=[name], id=name)
        self._scheduler.start()
        for name in self.missed_jobs(now):
            logger.info("작업 %s: 놓친 실행을 보충", name)
            self.run_now(name)

    def shutdown(self, wait_seconds: float = SHUTDOWN_WAIT_SECONDS) -> None:
        """새 작업의 시작을 막고, 실행 중인 작업이 끝나기를 제한 시간까지 기다린다."""
        if self.running:
            self._scheduler.shutdown(wait=False)
        deadline = time.monotonic() + wait_seconds
        while self.running_jobs() and time.monotonic() < deadline:
            time.sleep(0.1)
        if still_running := self.running_jobs():
            logger.warning("종료 대기 시간 초과, 실행 중인 작업: %s", ", ".join(still_running))

    def _job(self, name: str) -> Job:
        if name not in self.jobs:
            raise KeyError(f"알 수 없는 작업: {name}")
        return self.jobs[name]

    def _record_start(self, name: str) -> int:
        with self._context.session_factory() as session:
            run = CollectRun(job=name, started_at=dt.datetime.now(dt.UTC), status=RunStatus.RUNNING)
            session.add(run)
            session.commit()
            return run.id

    def _record_finish(
        self,
        run_id: int,
        status: RunStatus,
        row_count: int = 0,
        adapter: str | None = None,
        error_kind: ErrorKind | None = None,
        error_message: str | None = None,
        raw_response: str | None = None,
    ) -> None:
        with self._context.session_factory() as session:
            run = session.get_one(CollectRun, run_id)
            run.status = status
            run.finished_at = dt.datetime.now(dt.UTC)
            run.row_count = row_count
            run.adapter = adapter
            run.error_kind = error_kind
            run.error_message = error_message
            run.raw_response = raw_response
            session.commit()
