"""JSON 경로. 모두 조회 전용이다."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from alpha_desk import queries
from alpha_desk.web import get_session

router = APIRouter(prefix="/api")


@router.get("/collect/status")
def collect_status(
    request: Request, session: Annotated[Session, Depends(get_session)]
) -> dict[str, Any]:
    """실행 중인 작업과 작업별 마지막 결과. 실행한 적이 없는 작업은 값이 null이다."""
    scheduler = request.app.state.scheduler
    last_runs = queries.last_runs(session, scheduler.jobs)
    jobs = []
    for name in scheduler.jobs:
        run = last_runs.get(name)
        jobs.append(
            {
                "job": name,
                "status": run and run.status,
                "started_at": run and run.started_at.isoformat(),
                "finished_at": run and run.finished_at and run.finished_at.isoformat(),
                "row_count": run and run.row_count,
            }
        )
    return {"running": scheduler.running_jobs(), "jobs": jobs}
