"""JSON 경로. 모두 조회 전용이다."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from alpha_desk import queries
from alpha_desk.models import Symbol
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


def _symbol_missing(symbol_id: int) -> JSONResponse:
    """없는 종목의 응답. 앱의 404 처리는 오류 화면(HTML)을 주므로 JSON으로 직접 답한다."""
    return JSONResponse({"detail": f"종목을 찾지 못했습니다: {symbol_id}"}, status_code=404)


@router.get("/symbols/{symbol_id}/bars", response_model=None)
def symbol_bars(
    symbol_id: int, session: Annotated[Session, Depends(get_session)]
) -> list[dict[str, Any]] | JSONResponse:
    """저장된 일봉 전체. 날짜 오름차순이다."""
    if session.get(Symbol, symbol_id) is None:
        return _symbol_missing(symbol_id)
    return [
        {
            "time": bar.date.isoformat(),
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume,
        }
        for bar in queries.daily_bars(session, symbol_id)
    ]


@router.get("/symbols/{symbol_id}/flows", response_model=None)
def symbol_flows(
    symbol_id: int, session: Annotated[Session, Depends(get_session)]
) -> list[dict[str, Any]] | JSONResponse:
    """최근 60거래일의 투자자별 순매수(원). 날짜 오름차순이다."""
    if session.get(Symbol, symbol_id) is None:
        return _symbol_missing(symbol_id)
    return [
        {
            "time": flow.date.isoformat(),
            "foreign_net": flow.foreign_net,
            "institution_net": flow.institution_net,
            "individual_net": flow.individual_net,
        }
        for flow in queries.recent_flows(session, symbol_id)
    ]
