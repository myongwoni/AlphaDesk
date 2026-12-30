"""조회 화면과 상태 확인."""

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from alpha_desk import queries, routing, settings
from alpha_desk.alerts import big_moves
from alpha_desk.domain import EventCategory, Importance, Market, Region, Sentiment, SymbolKind
from alpha_desk.models import Event
from alpha_desk.scheduler import KST
from alpha_desk.web import current_time, format_date, get_session, price_precision, render

router = APIRouter()

MARKET_LABELS = {Market.KR: "국장", Market.US: "미장"}
# 이벤트의 지역, 분류, 출처의 화면 이름. 표에 없는 출처(어댑터)는 이름 그대로 적는다
REGION_LABELS = {Region.KR: "한국", Region.US: "미국", Region.ETC: "기타"}
CATEGORY_LABELS = {
    EventCategory.POLICY: "통화정책",
    EventCategory.DATA: "지표 발표",
    EventCategory.MARKET: "시장 일정",
    EventCategory.EARNINGS: "실적",
    EventCategory.POLITICS: "정치",
    EventCategory.OTHER: "기타",
}
SOURCE_LABELS = {"rule": "규칙", "manual": "직접"}
# 관심종목 표의 "신규 공시"로 세는 한국 날짜의 수(오늘과 어제)
NEW_DISCLOSURE_DAYS = 2
# 대시보드에서 종목 이름 옆에 실적 발표를 알리는 기간(오늘부터 이 일수 뒤까지)
EARNINGS_SOON_DAYS = 7
# AI 요약의 분위기를 적는 글자와 색(상승·하락·보합). 표에 없는 값은 적지 않는다
SENTIMENT_LABELS = {
    Sentiment.POSITIVE: ("호재", "up"),
    Sentiment.NEGATIVE: ("악재", "down"),
    Sentiment.NEUTRAL: ("중립", "flat"),
}


def _days_after(days: int) -> str:
    """실적 발표까지 남은 일수. 오늘은 `오늘`, 그 밖은 `3일 뒤`처럼 쓴다."""
    return "오늘" if days == 0 else f"{days}일 뒤"


def _next_earnings_text(event: Event | None, today: dt.date) -> str | None:
    """종목 상세의 실적 구역 제목 옆에 적는 글. `27/01/27 (27일 뒤) · 장 마감 뒤`."""
    if event is None:
        return None
    text = f"{format_date(event.date)} ({_days_after((event.date - today).days)})"
    return f"{text} · {event.note}" if event.note else text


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
    today = now.astimezone(KST).date()
    # 신규 공시와 뉴스는 한국 날짜로 어제 0시부터 오늘 끝까지 접수·게시된 것이다
    start = dt.datetime.combine(
        today - dt.timedelta(days=NEW_DISCLOSURE_DAYS - 1), dt.time.min, KST
    )
    end = start + dt.timedelta(days=NEW_DISCLOSURE_DAYS)
    # 공시와 뉴스는 주식만 수집한다. 그 밖의 종목은 세지 않고 화면에 `-`로 적는다
    stock_ids = [quote.symbol.id for quote in quotes if quote.symbol.kind == SymbolKind.STOCK]
    new_disclosures = queries.disclosure_counts(session, stock_ids, start, end)
    news = queries.news_counts(session, stock_ids, start, end)
    # 실적 발표일은 미국 종목만 받는다. 남은 일수는 한국 날짜로 센다
    earnings = queries.next_earnings(session, stock_ids, today) if selected == Market.US else {}
    # 기본 정렬은 등락률 내림차순이고 등락률이 없는 종목은 뒤에 둔다
    quotes.sort(key=lambda quote: (quote.change_pct is None, -(quote.change_pct or 0)))
    # 기준일은 지수의 가장 최근 날짜이고, 지수 일봉이 없으면 관심종목에서 찾는다
    index_dates = [quote.date for quote in indices if quote.date]
    watch_dates = [quote.date for quote in quotes if quote.date]
    kiwoom = routing.get("kiwoom")
    move_pct = settings.get(session, "alert.move_pct")
    context = {
        "active": "dashboard",
        "market": selected,
        "markets": MARKET_LABELS,
        "indices": indices,
        "quotes": quotes,
        # 급등락 알림 기준을 넘어 줄을 강조할 종목. 알림과 같은 판정이라
        # 최신 일봉이 그 시장의 기준일보다 앞선 종목은 강조하지 않는다
        "big_moves": {quote.symbol.id for quote in big_moves(quotes, indices, move_pct)[1]},
        # 공시와 뉴스를 수집하는 종목(주식)만 싣는다. 없는 종목은 화면에 `-`로 적는다
        "new_disclosures": {
            symbol_id: new_disclosures.get(symbol_id, 0) for symbol_id in stock_ids
        },
        "news_counts": {symbol_id: news.get(symbol_id, 0) for symbol_id in stock_ids},
        # 7일 이내에 실적 발표가 있는 종목의 이름 옆에 적는 글(`실적 3일 뒤`, `실적 오늘`)
        "earnings_soon": {
            symbol_id: f"실적 {_days_after((event.date - today).days)}"
            for symbol_id, event in earnings.items()
            if (event.date - today).days <= EARNINGS_SOON_DAYS
        },
        "disclosures": queries.market_disclosures(session, selected),
        "macro_stats": _briefing_macro(session, selected, today),
        "as_of": max(index_dates or watch_dates, default=None),
        # 키가 없어서 일봉을 한 번도 받지 못한 상태. 이유와 할 일을 화면에 적는다
        "kiwoom_missing": not (index_dates or watch_dates)
        and (kiwoom is None or not kiwoom.available()),
    }
    return render(request, session, "dashboard.html", context)


def _briefing_macro(session: Session, market: Market, today: dt.date) -> list[queries.MacroStat]:
    """그 시장의 브리핑에 싣는 거시지표의 최신 값과 변화. 설정 `briefing.macro`의 순서다.

    설정에 적혔지만 없거나 꺼진 지표는 뺀다. 최신 두 값만 쓰므로 최근 값만 읽는다.
    """
    codes = settings.get(session, "briefing.macro").get(market, [])
    by_code = {series.code: series for series in queries.macro_series(session)}
    chosen = [by_code[code] for code in codes if code in by_code]
    start = today - dt.timedelta(days=queries.MACRO_STAT_DAYS)
    return queries.macro_stats(chosen, queries.macro_points(session, chosen, start))


@router.get("/macro")
def macro(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    now: Annotated[dt.datetime, Depends(current_time)],
) -> HTMLResponse:
    today = now.astimezone(KST).date()  # 이벤트의 "오늘"은 한국 날짜다
    upcoming_days = settings.get(session, "event.upcoming_days")
    past_days = settings.get(session, "event.past_days")
    # 꺼진 지표도 읽는다. 카드에는 싣지 않지만 이벤트의 관련 지표 이름과 영향에 쓴다
    series = queries.macro_series(session, active_only=False)
    # 카드의 최신 두 값과 지난 이벤트의 영향에 쓸 만큼만 읽는다(차트는 API가 따로 읽는다)
    points = queries.macro_points(
        session, series, today - dt.timedelta(days=queries.MACRO_STAT_DAYS + past_days)
    )
    by_code = {item.code: item for item in series}
    events = queries.events_between(
        session, today - dt.timedelta(days=past_days), today + dt.timedelta(days=upcoming_days)
    )
    context = {
        "active": "macro",
        "stats": queries.macro_stats([item for item in series if item.is_active], points),
        # (이벤트, 남은 일수). 오늘 것은 다가오는 쪽에 둔다
        "upcoming": [(event, (event.date - today).days) for event in events if event.date >= today],
        # (이벤트, 관련 지표가 움직인 폭). 최근 것이 위다
        "past": [
            (event, queries.macro_impacts(event, by_code, points))
            for event in reversed(events)
            if event.date < today
        ],
        "upcoming_days": upcoming_days,
        "past_days": past_days,
        "series_names": {item.code: item.name for item in series},
        "regions": REGION_LABELS,
        "categories": CATEGORY_LABELS,
        "high": Importance.HIGH,
    }
    return render(request, session, "macro.html", context)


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
    today = now.astimezone(KST).date()
    as_of = quote.date or today
    summary = queries.latest_summary(session, symbol.id) if show_company else None
    # 실적 발표일은 미국 관심종목만 받는다. 남은 일수는 한국 날짜로 센다
    next_earnings = (
        queries.next_earnings(session, [symbol.id], today).get(symbol.id)
        if show_company and symbol.market == Market.US
        else None
    )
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
        "next_earnings": _next_earnings_text(next_earnings, today),
        "disclosures": queries.recent_disclosures(session, symbol.id) if show_company else None,
        "news": queries.recent_news(session, symbol.id) if show_company else None,
        "summary": summary,
        # (글자, 색). 요약이 없거나 모르는 분위기면 `None`이다
        "sentiment": SENTIMENT_LABELS.get(summary.sentiment) if summary else None,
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
