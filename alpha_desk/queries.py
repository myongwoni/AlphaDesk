"""화면과 메시지가 함께 쓰는 조회 함수."""

from collections.abc import Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from alpha_desk.domain import Market, RunStatus
from alpha_desk.models import CollectRun, Symbol


def watchlist(session: Session, market: Market) -> list[Symbol]:
    """켜져 있는 관심종목을 이름순으로 돌려준다."""
    return list(
        session.scalars(
            select(Symbol)
            .where(Symbol.market == market, Symbol.is_watch, Symbol.is_active)
            .order_by(Symbol.name)
        )
    )


def watch_symbols(session: Session) -> list[Symbol]:
    """관심종목 전체. 꺼진 것도 포함하며 시장, 이름순이다."""
    return list(
        session.scalars(select(Symbol).where(Symbol.is_watch).order_by(Symbol.market, Symbol.name))
    )


def last_runs(session: Session, jobs: Iterable[str]) -> dict[str, CollectRun]:
    """작업별 마지막 실행. 실행한 적이 없는 작업은 빠진다."""
    latest_ids = (
        select(func.max(CollectRun.id))
        .where(CollectRun.job.in_(list(jobs)))
        .group_by(CollectRun.job)
    )
    runs = session.scalars(select(CollectRun).where(CollectRun.id.in_(latest_ids)))
    return {run.job: run for run in runs}


def recent_runs(session: Session, limit: int = 100, failed_only: bool = False) -> list[CollectRun]:
    """수집 이력을 최근 것부터 돌려준다."""
    query = select(CollectRun).order_by(CollectRun.id.desc()).limit(limit)
    if failed_only:
        query = query.where(CollectRun.status == RunStatus.FAILED)
    return list(session.scalars(query))


def failed_job_count(session: Session, jobs: Iterable[str]) -> int:
    """마지막 실행이 실패인 작업의 수."""
    return sum(run.status == RunStatus.FAILED for run in last_runs(session, jobs).values())
