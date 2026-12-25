"""조회 화면과 상태 확인."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from alpha_desk import queries
from alpha_desk.domain import Market
from alpha_desk.web import get_session, render

router = APIRouter()

MARKET_LABELS = {Market.KR: "국장", Market.US: "미장"}


def parse_market(value: str) -> Market:
    try:
        return Market(value)
    except ValueError:
        raise HTTPException(400, f"알 수 없는 시장입니다: {value}") from None


@router.get("/")
def dashboard(
    request: Request, session: Annotated[Session, Depends(get_session)], market: str = Market.KR
) -> HTMLResponse:
    selected = parse_market(market)
    context = {
        "active": "dashboard",
        "market": selected,
        "markets": MARKET_LABELS,
        "symbols": queries.watchlist(session, selected),
    }
    return render(request, session, "dashboard.html", context)


@router.get("/health")
def health(request: Request, session: Annotated[Session, Depends(get_session)]) -> JSONResponse:
    try:
        session.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        return JSONResponse({"status": "error", "detail": f"DB 조회 실패: {exc}"}, status_code=503)
    # 스케줄러를 켜도록 만든 앱에서만 실행 여부를 본다
    if request.app.state.run_scheduler and not request.app.state.scheduler.running:
        return JSONResponse(
            {"status": "error", "detail": "스케줄러가 실행 중이 아닙니다"}, status_code=503
        )
    return JSONResponse({"status": "ok"})
