"""조회 화면과 상태 확인."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from alpha_desk import queries, routing
from alpha_desk.domain import Market, SymbolKind
from alpha_desk.web import get_session, price_precision, render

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
    indices = queries.quotes(session, queries.indices(session, selected))
    quotes = queries.quotes(session, queries.watchlist(session, selected))
    # 기본 정렬은 등락률 내림차순이고 등락률이 없는 종목은 뒤에 둔다
    quotes.sort(key=lambda quote: (quote.change_pct is None, -(quote.change_pct or 0)))
    # 기준일은 지수의 가장 최근 날짜이고, 지수 일봉이 없으면 관심종목에서 찾는다
    index_dates = [quote.date for quote in indices if quote.date]
    watch_dates = [quote.date for quote in quotes if quote.date]
    kiwoom = routing.get("kiwoom")
    context = {
        "active": "dashboard",
        "market": selected,
        "markets": MARKET_LABELS,
        "indices": indices,
        "quotes": quotes,
        "as_of": max(index_dates or watch_dates, default=None),
        # 키가 없어서 일봉을 한 번도 받지 못한 상태. 이유와 할 일을 화면에 적는다
        "kiwoom_missing": not (index_dates or watch_dates)
        and (kiwoom is None or not kiwoom.available()),
    }
    return render(request, session, "dashboard.html", context)


@router.get("/symbols/{market}/{code}")
def symbol_detail(
    market: str, code: str, request: Request, session: Annotated[Session, Depends(get_session)]
) -> HTMLResponse:
    # 주소의 시장이 틀린 것도 없는 종목으로 본다
    symbol = queries.find_symbol(session, Market(market), code) if market in MARKET_LABELS else None
    if symbol is None:
        raise HTTPException(404, f"종목을 찾지 못했습니다: {market} {code}")
    # 수급은 국내 주식만 받는다. 지수와 ETF에는 구역을 두지 않는다
    show_flows = symbol.market == Market.KR and symbol.kind == SymbolKind.STOCK
    context = {
        "active": "dashboard",
        "symbol": symbol,
        "market_label": MARKET_LABELS[Market(symbol.market)],
        "quote": queries.quotes(session, [symbol])[0],
        "price_precision": price_precision(symbol),
        "show_flows": show_flows,
        # 일봉이 없어도 수급 행이 있으면 수급 차트를 그린다
        "has_flows": show_flows and bool(queries.recent_flows(session, symbol.id, 1)),
    }
    return render(request, session, "symbol.html", context)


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
