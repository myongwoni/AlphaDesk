"""작업 실행 틀과 스케줄러. 전체 구조 명세(DG03) 2절·5.1절·5.4절을 따른다."""

import datetime as dt
import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.collectors import (
    KST,
    JobContext,
    JobResult,
    disclosures,
    events,
    financials,
    flows,
    macro,
    merge_results,
    prices,
)
from alpha_desk.domain import AdapterError, ErrorKind, FormatChangedError, Market, RunStatus
from alpha_desk.models import CollectRun

logger = logging.getLogger(__name__)

SHUTDOWN_WAIT_SECONDS = 30
STALE_RUN_MESSAGE = "이전 실행이 중단됨"


@dataclass(frozen=True)
class Schedule:
    """한국시간 기준 일정. 하루에 여러 번 실행하는 작업은 시각을 여러 개 준다."""

    time: dt.time | tuple[dt.time, ...]
    days: str = "mon-sun"  # cron의 요일 표현 (예: "mon-fri")

    @property
    def times(self) -> tuple[dt.time, ...]:
        """실행 시각 전체. 이른 것부터다."""
        return tuple(sorted(self.time)) if isinstance(self.time, tuple) else (self.time,)

    def label(self) -> str:
        days = "매일" if self.days == "mon-sun" else self.days
        times = self.times
        minutes = [at.hour * 60 + at.minute for at in times]
        gaps = {later - earlier for earlier, later in zip(minutes, minutes[1:], strict=False)}
        if len(times) > 2 and len(gaps) == 1:
            # 간격이 고른 일정은 시각을 늘어놓지 않고 범위로 적는다
            return f"{days} {times[0]:%H:%M}~{times[-1]:%H:%M} {gaps.pop()}분 간격"
        return f"{days} {', '.join(f'{at:%H:%M}' for at in times)}"

    def trigger(self) -> BaseTrigger:
        """분이 같은 시각끼리 cron 하나로 묶는다. 시각이 하나면 cron 하나다."""
        hours_by_minute: dict[int, list[int]] = {}
        for at in self.times:
            hours_by_minute.setdefault(at.minute, []).append(at.hour)
        triggers = [
            CronTrigger(
                day_of_week=self.days,
                hour=",".join(str(hour) for hour in hours),
                minute=minute,
                timezone=KST,
            )
            for minute, hours in hours_by_minute.items()
        ]
        return triggers[0] if len(triggers) == 1 else OrTrigger(triggers)


def every_30_minutes(first_hour: int, last_hour: int) -> tuple[dt.time, ...]:
    """`first_hour`시 정각부터 `last_hour`시 정각까지 30분 간격의 시각."""
    half_hours = range(first_hour * 2, last_hour * 2 + 1)
    return tuple(dt.time(half // 2, half % 2 * 30) for half in half_hours)


@dataclass(frozen=True)
class Job:
    name: str
    label: str
    # `JobContext`를 받는다. 즉시 실행(`run_now`)이 넘기는 인자가 있으면 키워드로 더 받는다
    func: Callable[..., JobResult]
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


def disclosures_kr(context: JobContext) -> JobResult:
    """국내 공시 수집."""
    return disclosures.collect(context, Market.KR, dt.datetime.now(dt.UTC))


def disclosures_us(context: JobContext) -> JobResult:
    """미국 공시 수집."""
    return disclosures.collect(context, Market.US, dt.datetime.now(dt.UTC))


def collect_financials(context: JobContext, only_new: bool = False) -> JobResult:
    """재무 수집. 두 시장을 함께 받는다. `only_new`이면 재무가 없는 종목만 받는다(종목 등록 뒤)."""
    return financials.collect(context, dt.datetime.now(dt.UTC), only_new=only_new)


def collect_macro(context: JobContext) -> JobResult:
    """거시지표 수집."""
    return macro.collect(context, dt.datetime.now(dt.UTC))


def collect_events(context: JobContext) -> JobResult:
    """이벤트 수집. 지표 발표일을 받고 규칙 이벤트를 계산한다."""
    return events.collect(context, dt.datetime.now(dt.UTC))


JOBS: tuple[Job, ...] = (
    Job("collect_kr", "국내 수집", collect_kr, Schedule(dt.time(18, 0), "mon-fri")),
    Job("collect_us", "미국 수집", collect_us, Schedule(dt.time(7, 30), "tue-sat")),
    Job(
        "disclosures_kr", "국내 공시", disclosures_kr, Schedule(every_30_minutes(7, 20), "mon-fri")
    ),
    Job(
        "disclosures_us",
        "미국 공시",
        disclosures_us,
        Schedule((dt.time(7, 0), dt.time(19, 0), dt.time(23, 0))),
    ),
    Job("financials", "재무", collect_financials, Schedule(dt.time(9, 0), "sat")),
    # 아침에는 미국 지표의 전날 값을, 저녁에는 한국 지표의 그날 값을 받는다
    Job("macro", "거시지표", collect_macro, Schedule((dt.time(7, 30), dt.time(18, 0)))),
    Job("events", "이벤트", collect_events, Schedule(dt.time(7, 0))),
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
        # 즉시 실행 요청 가운데 아직 실행하지 않은 것: 작업 이름 → 작업 함수에 넘길 인자.
        # 작업이 도는 중에 받은 요청은 여기에 남았다가 그 실행이 끝난 직후 한 번 실행된다
        self._requests: dict[str, dict[str, Any]] = {}
        self._requests_lock = threading.Lock()
        self._stopping = False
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
        """작업을 실행하고 수집 이력에 기록한다. 이미 실행 중이면 실행하지 않고 False를 돌려준다.

        끝나면 그 사이에 받은 즉시 실행 요청을 이어서 실행한다.
        """
        job = self._job(name)
        if not self._locks[name].acquire(blocking=False):
            logger.info("작업 %s: 이미 실행 중이라 건너뜀", name)
            return False
        try:
            self._run_locked(job, {})
        finally:
            # 이력 기록이 실패해 예외가 나가는 길에서도 받아 둔 요청을 남기지 않는다
            self._run_requested(name)
        return True

    def run_now(self, name: str, **options: Any) -> None:
        """즉시 실행한다. 스케줄러가 켜져 있으면 백그라운드에 맡기고, 아니면 그 자리에서 한다.

        `options`는 작업 함수에 키워드 인자로 넘긴다. 작업이 실행 중이면 그 실행이 끝난 직후에
        실행한다. 아직 실행하지 않은 같은 작업의 요청은 한 번으로 합치고, 인자가 서로 다르면
        인자 없는 실행(전체)으로 합친다. 종료를 시작한 뒤의 요청은 받지 않는다.
        """
        self._job(name)
        if self._stopping:
            logger.info("작업 %s: 종료 중이라 실행 요청을 받지 않음", name)
            return
        with self._requests_lock:
            earlier = self._requests.get(name, options)
            self._requests[name] = options if earlier == options else {}
        if self.running:
            # 요청은 `_requests`에서 합치므로 스케줄러의 작업은 요청마다 따로 넣는다. id를 같게
            # 두면 앞선 요청의 처리가 끝나는 순간에 온 요청을 스케줄러가 버릴 수 있다
            self._scheduler.add_job(self._run_requested, args=[name])
        else:
            self._run_requested(name)

    def _run_requested(self, name: str) -> None:
        """아직 실행하지 않은 즉시 실행 요청을 실행한다. 실행하는 동안 또 받았으면 이어서 한다.

        작업이 실행 중이면 그대로 돌아간다. 요청은 남아 있다가 그 실행이 끝나면서 실행된다.
        실행이 예외로 끝나도(이력 기록 실패) 그 사이에 받은 요청은 마저 실행한 뒤에 예외를 낸다.
        """
        job, lock = self.jobs[name], self._locks[name]
        while not self._stopping:
            # 요청을 꺼내는 일과 실행 잠금을 잡는 일을 한 묶음으로 해야 요청이 두 번 실행되지 않는다
            with self._requests_lock:
                if name not in self._requests or not lock.acquire(blocking=False):
                    return
                options = self._requests.pop(name)
            recorded = False
            try:
                self._run_locked(job, options)
                recorded = True
            finally:
                if not recorded:
                    # 예외가 이 반복을 끊는다. 요청은 꺼낼 때마다 줄어들므로 끝없이 돌지 않는다
                    self._run_requested(name)

    def _run_locked(self, job: Job, options: dict[str, Any]) -> None:
        """실행 잠금을 잡은 채로 불러야 한다. 작업을 한 번 실행해 이력에 남기고 잠금을 푼다."""
        name = job.name
        try:
            run_id = self._record_start(name)
            try:
                result = job.func(self._context, **options)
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
            self._locks[name].release()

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
        # 실행 중에 받아 둔 요청도 새 작업이므로 시작하지 않는다
        self._stopping = True
        with self._requests_lock:
            self._requests.clear()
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
