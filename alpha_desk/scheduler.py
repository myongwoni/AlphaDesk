"""작업 실행 틀과 스케줄러. 전체 구조 명세(DG03) 2절·5.1절·5.4절을 따른다."""

import datetime as dt
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from alpha_desk import alerts, briefing, leading, queries, routing, settings
from alpha_desk.collectors import (
    KST,
    JobContext,
    JobResult,
    disclosures,
    events,
    financials,
    flows,
    format_changes_from,
    macro,
    merge_results,
    news,
    prices,
    sectors,
)
from alpha_desk.domain import AdapterError, ErrorKind, FormatChangedError, Market, RunStatus
from alpha_desk.models import CollectRun, News

logger = logging.getLogger(__name__)

SHUTDOWN_WAIT_SECONDS = 30
COLLECT_WAIT_SECONDS = 30 * 60  # 브리핑이 돌고 있는 수집을 기다리는 상한
COLLECT_POLL_SECONDS = 5
STALE_RUN_MESSAGE = "이전 실행이 중단됨"
ALERT_ERROR_NOTE = "알림 실패: 내부 오류"
SECTORS_SKIP_PREFIX = "섹터 수집·판정 안 함: "
BACKUP_SKIP_NOTE = "백업 안 함: BACKUP_DIR 미설정"
# 백업 파일의 이름. 오래된 백업을 지울 때 이 이름에 정확히 맞는 파일만 센다
BACKUP_NAME = re.compile(r"alpha-\d{8}\.db")
# 쓰다 만 사본과 SQLite가 그 옆에 만드는 파일
BACKUP_PART_NAME = re.compile(r"alpha-\d{8}\.db\.part(-journal|-wal|-shm)?")
# 일봉만 받은 실행의 표시. 브리핑이 이 줄이 있는 실행을 끝난 수집으로 보지 않는다
BARS_ONLY = JobResult(notes=(queries.BARS_ONLY_NOTE,))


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
    # 일정이 없는 작업은 요청받았을 때만 실행한다. 스케줄러에 등록하지 않고, 서버를 시작할 때
    # 놓친 작업으로 보충하지도 않는다
    schedule: Schedule | None
    # 먼저 끝나 있어야 하는 수집 작업의 이름(브리핑). 있으면 작업 함수가 그 수집을 기다리거나
    # 실행하는 함수를 `collect=` 인자로 받는다(`Scheduler.wait_or_run`)
    collects: str | None = None


def delete_old_runs(session: Session, days: int, now: dt.datetime) -> int:
    """시작한 지 `days`일이 지난 수집 이력을 지우고 지운 건수를 돌려준다."""
    result = session.execute(
        delete(CollectRun).where(CollectRun.started_at < now - dt.timedelta(days=days))
    )
    return result.rowcount


def delete_old_news(session: Session, days: int, now: dt.datetime) -> int:
    """게시된 지 `days`일이 지난 뉴스를 지우고 지운 건수를 돌려준다. AI 요약은 지우지 않는다."""
    result = session.execute(delete(News).where(News.published_at < now - dt.timedelta(days=days)))
    return result.rowcount


def cleanup(context: JobContext) -> JobResult:
    """수집 이력과 뉴스 정리. 보관 일수가 설정되지 않은(`null`) 것은 지우지 않는다."""
    now = dt.datetime.now(dt.UTC)
    deleted = 0
    with context.session_factory() as session:
        for key, delete_old in (
            ("retention.collect_run_days", delete_old_runs),
            ("retention.news_days", delete_old_news),
        ):
            days = settings.get(session, key)
            if days is not None:
                deleted += delete_old(session, days, now)
        session.commit()
    return JobResult(row_count=deleted)


def _remove_backup_parts(folder: Path) -> None:
    """쓰다 만 사본(`.part`)과 그 옆의 저널 파일을 지운다."""
    for path in folder.iterdir():
        if BACKUP_PART_NAME.fullmatch(path.name):
            path.unlink()


def backup_database(source: Path, folder: Path, day: dt.date, keep: int | None) -> Path:
    """DB를 `folder`의 `alpha-YYYYMMDD.db`로 복사하고 최근 `keep`개만 남긴다. 만든 파일을 돌려준다.

    임시 이름(`.part`)에 쓰고 무결성 확인을 통과한 뒤에 이름을 바꾸므로, 실패해도 기존 백업은
    그대로다. 같은 날의 파일이 있으면 새 것으로 바꾼다. `keep`이 `None`이면 지우지 않는다.
    `keep`은 설정에서 읽은 값이라 1 이상의 정수가 아니면 복사하기 전에 `ValueError`를 낸다.
    """
    if keep is not None and (isinstance(keep, bool) or not isinstance(keep, int) or keep < 1):
        # 잘못된 값을 고쳐 쓰지 않는다. 0이나 음수는 백업을 모두 지우라는 뜻이 된다
        raise ValueError(
            f"retention.backup_count는 1 이상의 정수이거나 null이어야 합니다: {keep!r}"
        )
    if folder.resolve() == source.parent.resolve():
        # 오래된 백업을 지우는 일이 DB 파일을 건드리지 않게 한다
        raise ValueError(f"BACKUP_DIR이 DB 파일의 폴더와 같습니다: {folder}")
    if not source.is_file():
        raise FileNotFoundError(f"백업할 DB 파일이 없습니다: {source}")
    folder.mkdir(parents=True, exist_ok=True)
    _remove_backup_parts(folder)
    target = folder / f"alpha-{day:%Y%m%d}.db"
    part = folder / f"{target.name}.part"
    try:
        # 원본은 읽기 전용으로 연다(없는 파일을 빈 DB로 만들지 않는다). 사본은 복사한 연결에서
        # 확인까지 마친다. 다시 열면 그 사이에 바뀐 파일이나 새로 생긴 빈 DB를 확인하게 된다
        with (
            closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as original,
            closing(sqlite3.connect(part)) as copy,
        ):
            # 한 번에 전체를 복사한다. WAL에서는 읽는 동안 다른 연결의 쓰기를 막지 않고, 나눠서
            # 복사하면 그 사이의 쓰기마다 처음부터 다시 하게 된다
            original.backup(copy)
            # 사본은 원본의 WAL 방식을 물려받는다. 파일 하나로 끝나게 바꾼 뒤에 확인한다
            copy.execute("PRAGMA journal_mode=DELETE")
            problems = [row[0] for row in copy.execute("PRAGMA integrity_check")]
            tables = copy.execute("SELECT count(*) FROM sqlite_master WHERE type='table'")
            table_count = tables.fetchone()[0]
        if problems != ["ok"]:
            raise RuntimeError(f"백업 사본의 무결성 확인 실패: {'; '.join(problems[:3])}")
        if table_count == 0:
            # 빈 DB도 무결성 확인은 통과한다
            raise RuntimeError(f"백업 사본에 테이블이 없습니다: 원본 {source}")
        part.replace(target)
    finally:
        # 성공했으면 남은 것이 없다. 실패했으면 쓰다 만 사본을 남기지 않는다.
        # 여기서 난 오류가 백업이 실패한 원래 원인을 가리지 않게 로그에만 남긴다
        try:
            _remove_backup_parts(folder)
        except OSError:
            logger.warning("쓰다 만 백업 사본을 지우지 못했습니다: %s", folder, exc_info=True)
    backups = sorted(
        path for path in folder.iterdir() if BACKUP_NAME.fullmatch(path.name) and path.is_file()
    )
    # 방금 만든 백업은 세기만 하고 지우지 않는다(이름이 더 뒤인 파일이 있어도 남는다)
    others = [path for path in backups if path != target]
    old = [] if keep is None else others[: max(len(backups) - keep, 0)]
    for path in old:
        path.unlink()
    logger.info(
        "DB 백업 %s: %d바이트, 오래된 백업 %d개 삭제", target.name, target.stat().st_size, len(old)
    )
    return target


def backup(context: JobContext) -> JobResult:
    """DB 백업. 백업 폴더(`BACKUP_DIR`)를 정하지 않았으면 하지 않고 성공으로 끝낸다."""
    folder = context.config.backup_dir
    if folder is None:
        return JobResult(notes=(BACKUP_SKIP_NOTE,))
    with context.session_factory() as session:
        keep = settings.get(session, "retention.backup_count")
    backup_database(context.config.db_path, folder, dt.datetime.now(KST).date(), keep)
    return JobResult(row_count=1)


def _alert(send: Callable[[], tuple[str, ...]]) -> JobResult:
    """알림을 보내고, 수집 이력에 덧붙일 실패 문구를 `notes`에 담아 돌려준다.

    알림은 수집 결과를 저장한 뒤에 보낸다. 알림에서 난 오류가 저장된 수집을 실패로 만들지
    않도록, 발송 함수가 잡지 않는 예외(어댑터 오류가 아닌 것)를 여기 한 곳에서 잡는다.
    """
    try:
        return JobResult(notes=send())
    except Exception:  # 작업 실행 틀의 일부다. 로그에 남기고 이력에 문구로 알린다
        logger.exception("알림 발송 중 내부 오류")
        return JobResult(notes=(ALERT_ERROR_NOTE,))


def _collect_bars(context: JobContext, market: Market) -> JobResult:
    """일봉을 수집한 뒤 급등락을 알린다."""
    today = dt.datetime.now(KST).date()
    result = prices.collect(context, market, today)
    moves = _alert(lambda: alerts.send_moves(context, market, dt.datetime.now(dt.UTC)))
    return merge_results(result, moves)


def _collect_disclosures(context: JobContext, market: Market) -> JobResult:
    """공시를 수집한 뒤 새 공시를 알린다."""
    result = disclosures.collect(context, market, dt.datetime.now(dt.UTC))
    sent = _alert(lambda: alerts.send_disclosures(context, market, dt.datetime.now(dt.UTC)))
    return merge_results(result, sent)


def _collect_sectors(context: JobContext, market: Market, bars: JobResult) -> JobResult:
    """섹터를 수집하고 주도 섹터·주도주를 판정한다. `bars`는 앞선 일봉 단계의 결과다.

    섹터 값의 날짜가 기준 지수의 마지막 일봉 날짜라, 그 지수의 일봉을 받지 못한 날에는 둘 다
    하지 않는다(오늘 값이 전 거래일 날짜로 저장된다). 일부 테마가 실패해도 판정은 한다.
    수집이 오류로 끝나면 판정은 하지 않는다.
    """
    with context.session_factory() as session:
        benchmark = settings.get(session, "leading.benchmark").get(market)
    if f"{market}:{benchmark}" in bars.failed_targets:
        logger.warning("섹터 %s 건너뜀: 기준 지수 %s의 일봉을 받지 못했습니다", market, benchmark)
        return JobResult(
            failed_targets=(f"{market}:sectors",),
            notes=(f"{SECTORS_SKIP_PREFIX}{market} (기준 지수 {benchmark} 일봉 실패)",),
        )
    # 이 단계의 오류(잘못된 설정값, DB 잠금)가 앞 단계의 건수와 실패 대상을 지우지 않게 한다
    try:
        collected = sectors.collect(context, market, dt.datetime.now(dt.UTC))
    except (ValueError, SQLAlchemyError) as exc:
        return _sector_step_failed(market, "sectors", "섹터 수집", exc)
    try:
        judged = leading.judge(context, market)
    except (ValueError, SQLAlchemyError) as exc:
        judged = _sector_step_failed(market, "leading", "판정", exc)
    return merge_results(collected, judged)


def _sector_step_failed(market: Market, target: str, step: str, error: Exception) -> JobResult:
    """섹터 수집이나 판정에서 난 오류를 로그에 남기고, 실패 대상과 원인 문구로 바꾼다."""
    logger.error("%s %s 실패", step, market, exc_info=error)
    # DB 오류의 문구는 둘째 줄부터 SQL 문이다. 원인이 적힌 첫 줄만 이력에 남긴다
    cause = (str(error) or repr(error)).splitlines()[0]
    return JobResult(
        failed_targets=(f"{market}:{target}",), notes=(f"{step} 실패: {market} ({cause})",)
    )


def collect_kr(context: JobContext, bars_only: bool = False) -> JobResult:
    """국내 수집. 단계를 차례로 실행하고 결과를 합친다. 급등락 알림은 일봉 바로 뒤에 보낸다.

    `bars_only`이면 일봉과 수급만 받고 섹터 수집과 판정은 하지 않는다(종목 등록 뒤). 그런 실행은
    이력에 `일봉만 수집` 한 줄을 남긴다.
    """
    bars = _collect_bars(context, Market.KR)
    investor_flows = flows.collect(context, dt.datetime.now(KST).date())
    if bars_only:
        return merge_results(bars, investor_flows, BARS_ONLY)
    return merge_results(bars, investor_flows, _collect_sectors(context, Market.KR, bars))


def collect_us(context: JobContext, bars_only: bool = False) -> JobResult:
    """미국 수집. 한국시간 아침에 실행하므로 요청 종료일은 한국시간 오늘이면 충분하다.

    `bars_only`이면 일봉만 받고 섹터 수집과 판정은 하지 않는다(종목 등록 뒤). 그런 실행은 이력에
    `일봉만 수집` 한 줄을 남긴다.
    """
    bars = _collect_bars(context, Market.US)
    if bars_only:
        return merge_results(bars, BARS_ONLY)
    return merge_results(bars, _collect_sectors(context, Market.US, bars))


def disclosures_kr(context: JobContext) -> JobResult:
    """국내 공시 수집."""
    return _collect_disclosures(context, Market.KR)


def disclosures_us(context: JobContext) -> JobResult:
    """미국 공시 수집."""
    return _collect_disclosures(context, Market.US)


def collect_financials(context: JobContext, only_new: bool = False) -> JobResult:
    """재무 수집. 두 시장을 함께 받는다. `only_new`이면 재무가 없는 종목만 받는다(종목 등록 뒤)."""
    return financials.collect(context, dt.datetime.now(dt.UTC), only_new=only_new)


def collect_macro(context: JobContext) -> JobResult:
    """거시지표 수집."""
    return macro.collect(context, dt.datetime.now(dt.UTC))


def collect_events(context: JobContext) -> JobResult:
    """이벤트 수집. 지표 발표일을 받고 규칙 이벤트를 계산한다."""
    return events.collect(context, dt.datetime.now(dt.UTC))


def collect_news(context: JobContext) -> JobResult:
    """뉴스 수집. 두 시장을 함께 받는다."""
    return news.collect(context, dt.datetime.now(dt.UTC))


def _briefing(context: JobContext, market: Market, collect: Callable[[], bool | None]) -> JobResult:
    """그 시장의 브리핑을 만들어 저장하고 보낸다. 발송 실패도 이 작업의 실패다."""
    made = briefing.make(context, market, dt.datetime.now(dt.UTC), routing.text_writer(), collect)
    if made.day is None:
        return made.result
    sent = alerts.send_briefing(context, market, made.day, made.messages, dt.datetime.now(dt.UTC))
    return merge_results(made.result, sent)


def briefing_kr(context: JobContext, collect: Callable[[], bool | None]) -> JobResult:
    """국장 브리핑. 장 마감 뒤 수집과 저녁 뉴스 수집(18:00) 다음에 만든다."""
    return _briefing(context, Market.KR, collect)


def briefing_us(context: JobContext, collect: Callable[[], bool | None]) -> JobResult:
    """미장 브리핑. 미국 장이 끝난 한국시간 아침, 수집(07:30)과 뉴스 수집(07:00) 다음에 만든다."""
    return _briefing(context, Market.US, collect)


def _rejudge(context: JobContext, market: Market, start: dt.date | None) -> JobResult:
    """그 시장의 주도 섹터를 `start`부터 다시 판정한다. 메시지는 보내지 않는다.

    `start`가 없으면 처음부터다. `leading.judge`에 날짜를 주지 않으면 마지막 판정일 뒤만 판정하므로
    가장 이른 날짜를 넘긴다.
    """
    return leading.judge(context, market, start or dt.date.min)


def rejudge_kr(context: JobContext, start: dt.date | None = None) -> JobResult:
    """국장 주도 섹터 재계산. 관리의 기준 화면이 시작일과 함께 요청한다."""
    return _rejudge(context, Market.KR, start)


def rejudge_us(context: JobContext, start: dt.date | None = None) -> JobResult:
    """미장 주도 섹터 재계산. 관리의 기준 화면이 시작일과 함께 요청한다."""
    return _rejudge(context, Market.US, start)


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
    Job("news", "뉴스", collect_news, Schedule((dt.time(7, 0), dt.time(12, 0), dt.time(18, 0)))),
    Job(
        "briefing_kr",
        "국장 브리핑",
        briefing_kr,
        Schedule(dt.time(19, 0), "mon-fri"),
        collects="collect_kr",
    ),
    Job(
        "briefing_us",
        "미장 브리핑",
        briefing_us,
        Schedule(dt.time(8, 0), "tue-sat"),
        collects="collect_us",
    ),
    Job("cleanup", "이력·뉴스 정리", cleanup, Schedule(dt.time(4, 0))),
    Job("backup", "DB 백업", backup, Schedule(dt.time(4, 30))),
    # 관리의 기준 화면이 요청할 때만 실행한다
    Job("rejudge_kr", "국장 주도 섹터 재계산", rejudge_kr, None),
    Job("rejudge_us", "미장 주도 섹터 재계산", rejudge_us, None),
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

    def __init__(
        self,
        context: JobContext,
        jobs: Sequence[Job] = JOBS,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`sleep`과 `clock`(초 단위의 단조 시계)은 수집을 기다릴 때 쓴다. 테스트가 바꿔 넣는다."""
        self._context = context
        self._sleep, self._clock = sleep, clock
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

    def pending_jobs(self) -> list[str]:
        """즉시 실행 요청을 받아 두고 아직 시작하지 않은 작업."""
        with self._requests_lock:
            return list(self._requests)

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

    def wait_or_run(self, name: str, deadline: float | None = None) -> bool | None:
        """수집 작업이 돌고 있으면 끝나기를 기다리고, 아니면 한 번 실행한다.

        실행했으면 참, 기다려서 끝났으면 거짓, 그만뒀으면 `None`이다. 브리핑이 수집을 확인할 때
        쓴다. 실행은 `run_job`을 거쳐 잠금과 이력을 지킨다. 기다리는 것은 `deadline`(`clock`의
        시각. 주지 않으면 지금부터 `COLLECT_WAIT_SECONDS` 뒤)까지이고, 그때까지 끝나지 않거나
        종료를 시작했으면 그만둔다.
        """
        if self._stopping:
            return None
        if self.run_job(name):
            return True
        if deadline is None:
            deadline = self._clock() + COLLECT_WAIT_SECONDS
        while self._locks[name].locked():
            if self._stopping or self._clock() >= deadline:
                logger.warning("작업 %s: 끝나기를 기다리다 그만둠", name)
                return None
            self._sleep(COLLECT_POLL_SECONDS)
        return False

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
            if job.collects is not None:
                collects = job.collects
                # 이 실행이 수집을 여러 번 기다려도 합쳐서 상한을 넘지 않게 끝 시각을 함께 쓴다
                deadline = self._clock() + COLLECT_WAIT_SECONDS
                options = {**options, "collect": lambda: self.wait_or_run(collects, deadline)}
            try:
                result = job.func(self._context, **options)
            except Exception as exc:  # 작업 실행 틀은 모든 예외를 이력에 남기고 삼킨다
                logger.exception("작업 %s 실패", name)
                error = exc if isinstance(exc, AdapterError) else None
                status, message = RunStatus.FAILED, str(exc) or repr(exc)
                result = JobResult(
                    adapters=(error.adapter,) if error else (),
                    error_kind=error.kind if error else ErrorKind.UNEXPECTED,
                    raw_response=exc.raw_response if isinstance(exc, FormatChangedError) else None,
                    format_changes=format_changes_from(error),
                )
            else:
                if result.failed_targets:
                    status = RunStatus.FAILED
                    message = "실패한 대상: " + ", ".join(result.failed_targets)
                    logger.warning("작업 %s: %s", name, message)
                else:
                    status, message = RunStatus.SUCCESS, None
                    logger.info("작업 %s 성공: %d건", name, result.row_count)
            notes = result.notes
            if result.format_changes:
                # 이력을 끝맺기 직전에 알린다. 여기서 난 오류는 이력 기록을 막지 않는다
                now = dt.datetime.now(dt.UTC)
                changes = result.format_changes
                notes += _alert(
                    lambda: alerts.send_format_changes(self._context, job.label, changes, now)
                ).notes
            # 첫 줄은 작업의 실패 원인, 다음 줄부터는 덧붙인 문구(알림 실패)다.
            # 다른 어댑터가 대신 받아 성공했어도 형식 변경의 흔적(종류, 원본)은 이력에 남긴다
            lines = [message] if message else []
            self._record_finish(
                run_id,
                status,
                row_count=result.row_count,
                adapter=", ".join(result.adapters) or None,
                error_kind=result.error_kind,
                error_message="\n".join([*lines, *dict.fromkeys(notes)]) or None,
                raw_response=result.raw_response,
            )
        finally:
            self._locks[name].release()

    def missed_jobs(self, now: dt.datetime) -> list[str]:
        """마지막 성공 뒤로 예정 시각이 지난 작업. 성공한 적이 없으면 놓친 것으로 본다.

        일정이 없는 작업은 놓칠 일이 없으므로 넣지 않는다.
        """
        missed = []
        with self._context.session_factory() as session:
            for name, job in self.jobs.items():
                if job.schedule is None:
                    continue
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
            if job.schedule is not None:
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
