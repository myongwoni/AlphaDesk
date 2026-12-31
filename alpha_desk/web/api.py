"""JSON 경로. 모두 조회 전용이다."""

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from alpha_desk import queries, settings
from alpha_desk.collectors import years_before
from alpha_desk.models import SectorGroup, Symbol
from alpha_desk.scheduler import KST
from alpha_desk.web import GroupId, current_time, get_session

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


@router.get("/macro/{code}", response_model=None)
def macro_values(
    code: str,
    session: Annotated[Session, Depends(get_session)],
    now: Annotated[dt.datetime, Depends(current_time)],
) -> dict[str, Any] | JSONResponse:
    """거시지표 하나의 처음 적재 범위(`backfill.years`년) 값과, 그 지표가 관련 지표인 지난 이벤트.

    값은 화면에 보이는 값이다(`yoy` 지표는 전년 같은 달 대비 %). 꺼진 지표도 답한다.
    이벤트의 `date`는 이벤트 날짜, `time`은 차트에 점을 찍을 값의 날짜다
    (`queries.macro_event_date`). 가리키는 값이 `points`에 없는 이벤트는 싣지 않는다.
    """
    series = next(
        (item for item in queries.macro_series(session, active_only=False) if item.code == code),
        None,
    )
    if series is None:
        return JSONResponse({"detail": f"지표를 찾지 못했습니다: {code}"}, status_code=404)
    today = now.astimezone(KST).date()
    # 수집이 처음 적재하는 범위와 같다(`collectors/macro.py`)
    start = years_before(today, settings.get(session, "backfill.years"))
    points = queries.macro_points(session, [series], start)[series.id]
    events = []
    for event in queries.events_between(session, start, today):
        if code not in (event.related or []):
            continue
        time = queries.macro_event_date(series, points, event.date)
        if time is not None:
            events.append(
                {
                    "date": event.date.isoformat(),
                    "time": time.isoformat(),
                    "title": event.title,
                    "importance": event.importance,
                }
            )
    return {
        "code": series.code,
        "name": series.name,
        "unit": series.unit,
        "points": [{"time": point.date.isoformat(), "value": point.value} for point in points],
        "events": events,
    }


@router.get("/sectors/{group_id}/returns", response_model=None)
def sector_returns(
    group_id: GroupId, session: Annotated[Session, Depends(get_session)]
) -> dict[str, Any] | JSONResponse:
    """섹터 그룹의 저장된 기간 수익률(%) 전체. 날짜 오름차순이다.

    점마다 판정 기간(`leading.periods`)을 키로 값을 싣고, 값이 없는 기간은 그 점에서 키를 뺀다.
    판정 기간의 값이 하나도 없는 날짜는 싣지 않는다. 꺼진 그룹도 답한다.
    """
    if session.get(SectorGroup, group_id) is None:
        return JSONResponse({"detail": f"섹터 그룹을 찾지 못했습니다: {group_id}"}, status_code=404)
    periods = settings.get(session, "leading.periods")
    points = []
    for date, values in queries.sector_returns(session, group_id):
        shown = {str(period): values[period] for period in periods if period in values}
        if shown:
            points.append({"time": date.isoformat(), **shown})
    return {"periods": periods, "points": points}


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
