"""조회 화면과 상태 확인."""

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from alpha_desk import queries, routing
from alpha_desk.domain import Market, SymbolKind
from alpha_desk.scheduler import KST
from alpha_desk.web import current_time, get_session, price_precision, render

router = APIRouter()

MARKET_LABELS = {Market.KR: "국장", Market.US: "미장"}
# 관심종목 표의 "신규 공시"로 세는 한국 날짜의 수(오늘과 어제)
NEW_DISCLOSURE_DAYS = 2


def parse_market(value: str) -> Market:
    try:
        return Market(value)
    except ValueError:
        raise HTTPException(400, f"알 수 없는 시장입니다: {value}") from None


@router.get("/")
def dashboard(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    now: Annotated[dt.datetime, Depends(current_time)],
    market: str = Market.KR,
) -> HTMLResponse:
    selected = parse_market(market)
    indices = queries.quotes(session, queries.indices(session, selected))
    quotes = queries.quotes(session, queries.watchlist(session, selected))
    # 신규 공시는 한국 날짜로 어제 0시부터 오늘 끝까지 접수된 것이다
    start = dt.datetime.combine(
        now.astimezone(KST).date() - dt.timedelta(days=NEW_DISCLOSURE_DAYS - 1), dt.time.min, KST
    )
    new_disclosures = queries.disclosure_counts(
        session,
        [quote.symbol.id for quote in quotes],
        start,
        start + dt.timedelta(days=NEW_DISCLOSURE_DAYS),
    )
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
        # 공시를 수집하는 종목(주식)만 싣는다. 없는 종목은 화면에 `-`로 적는다
        "new_disclosures": {
            quote.symbol.id: new_disclosures.get(quote.symbol.id, 0)
            for quote in quotes
            if quote.symbol.kind == SymbolKind.STOCK
        },
        "disclosures": queries.market_disclosures(session, selected),
        "as_of": max(index_dates or watch_dates, default=None),
        # 키가 없어서 일봉을 한 번도 받지 못한 상태. 이유와 할 일을 화면에 적는다
        "kiwoom_missing": not (index_dates or watch_dates)
        and (kiwoom is None or not kiwoom.available()),
    }
    return render(request, session, "dashboard.html", context)


@router.get("/symbols/{market}/{code}")
def symbol_detail(
    market: str,
    code: str,
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    now: Annotated[dt.datetime, Depends(current_time)],
) -> HTMLResponse:
    # 주소의 시장이 틀린 것도 없는 종목으로 본다
    symbol = queries.find_symbol(session, Market(market), code) if market in MARKET_LABELS else None
    if symbol is None:
        raise HTTPException(404, f"종목을 찾지 못했습니다: {market} {code}")
    # 수급은 국내 주식만 받는다. 지수와 ETF에는 구역을 두지 않는다
    show_flows = symbol.market == Market.KR and symbol.kind == SymbolKind.STOCK
    # 공시와 재무는 관심종목인 주식만 수집한다. 그 밖의 종목에는 구역을 두지 않고
    # 투자 지표도 계산하지 않는다(시세만 보여 준다)
    show_company = symbol.is_watch and symbol.kind == SymbolKind.STOCK
    quote = queries.quotes(session, [symbol])[0]
    # 투자 지표의 기준일은 최신 일봉의 날짜이고, 일봉이 없으면 오늘(한국 날짜)이다
    as_of = quote.date or now.astimezone(KST).date()
    context = {
        "active": "dashboard",
        "symbol": symbol,
        "market_label": MARKET_LABELS[Market(symbol.market)],
        "quote": quote,
        "valuation": queries.valuation(session, symbol, quote.close, as_of)
        if show_company
        else queries.Valuation(),
        "show_company": show_company,
        "earnings": queries.earnings(session, symbol.id) if show_company else None,
        "disclosures": queries.recent_disclosures(session, symbol.id) if show_company else None,
        # 서식은 미국 공시에만 있다
        "show_form": symbol.market == Market.US,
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
