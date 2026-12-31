"""조회 화면과 상태 확인."""

import datetime as dt
import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from alpha_desk import leading, queries, routing, settings
from alpha_desk.alerts import big_moves
from alpha_desk.collectors import MARKET_ZONES
from alpha_desk.domain import (
    EventCategory,
    Importance,
    Market,
    Region,
    SectorGroupKind,
    Sentiment,
    SymbolKind,
)
from alpha_desk.models import Event, MarketBriefing
from alpha_desk.scheduler import KST
from alpha_desk.web import (
    GroupId,
    current_time,
    format_date,
    get_session,
    price_precision,
    render,
)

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
# 섹터 그룹 종류의 화면 이름. 종류 고르기의 순서이기도 하다. 관리 화면도 함께 쓴다
SECTOR_KIND_LABELS = {
    SectorGroupKind.THEME: "테마",
    SectorGroupKind.ETF: "대표 ETF",
    SectorGroupKind.CUSTOM: "사용자 정의",
}
SECTOR_QUERY_MAX_LENGTH = 50  # 섹터 이름 검색어의 길이. 넘는 부분은 잘라 쓴다
DATE_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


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


def parse_sector_kind(value: str) -> str:
    """섹터 그룹을 거르는 종류. 빈 값은 전체이고 모르는 종류는 400이다."""
    if value and value not in SECTOR_KIND_LABELS:
        raise HTTPException(400, f"알 수 없는 종류입니다: {value}")
    return value


def parse_sector_query(value: str) -> str:
    """섹터 이름 검색어. 앞뒤 공백을 떼고 `SECTOR_QUERY_MAX_LENGTH`자까지만 쓴다."""
    return value.strip()[:SECTOR_QUERY_MAX_LENGTH]


def parse_date(text: str) -> dt.date | None:
    """`2027-01-27` 꼴의 날짜. 꼴이 다르거나(`20270127`, `2027-W04-3`) 없는 날짜면 `None`이다."""
    if not DATE_PATTERN.fullmatch(text):
        return None
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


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
    # 주도 섹터는 기준 지수의 마지막 일봉 날짜에 저장된 판정이다. 날짜는 위에서 읽은 지수 시세에서
    # 얻고, 기준 지수가 꺼져 있거나 시세가 없을 때만 따로 조회한다
    benchmark = settings.get(session, "leading.benchmark").get(selected)
    leading_day = next(
        (quote.date for quote in indices if quote.symbol.code == benchmark), None
    ) or queries.benchmark_day(session, selected)
    context = {
        "active": "dashboard",
        "market": selected,
        "markets": MARKET_LABELS,
        "indices": indices,
        "leaders": queries.leading_sectors(session, selected, leading_day)[0]
        if leading_day
        else [],
        "leading_period": settings.get(session, "leading.periods")[0],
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
        "macro_stats": queries.briefing_macro(session, selected, today),
        "as_of": max(index_dates or watch_dates, default=None),
        # 키가 없어서 일봉을 한 번도 받지 못한 상태. 이유와 할 일을 화면에 적는다
        "kiwoom_missing": not (index_dates or watch_dates)
        and (kiwoom is None or not kiwoom.available()),
    }
    return render(request, session, "dashboard.html", context)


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
    # 수급은 국내 주식만 받는다. 지수와 ETF에는 구역을 두지 않는다. 일봉이 없어도 수급 행이
    # 있으면 수급 차트를 그린다
    kr_stock = symbol.market == Market.KR and symbol.kind == SymbolKind.STOCK
    has_flows = kr_stock and bool(queries.recent_flows(session, symbol.id, 1))
    # 관심종목이 아닌 종목(섹터 구성으로 자동 등록된 종목)은 수급을 받지 않는다. 빈 구역을 숨긴다
    show_flows = kr_stock and (symbol.is_watch or has_flows)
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
        "has_flows": has_flows,
    }
    return render(request, session, "symbol.html", context)


@router.get("/sectors")
def sectors(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    market: str = Market.KR,
    q: str = "",
    kind: str = "",
) -> HTMLResponse:
    selected = parse_market(market)
    kind = parse_sector_kind(kind)
    ranking = leading.ranking(session, selected)
    # 주도 섹터와 주도주는 기준일에 저장된 판정이고, 점수와 전체 순위는 지금 계산한 값이다
    leaders, exited = (
        queries.leading_sectors(session, selected, ranking.day) if ranking.day else ([], [])
    )
    name = parse_sector_query(q)
    benchmark = settings.get(session, "leading.benchmark").get(selected)
    context = {
        "active": "sectors",
        "market": selected,
        "markets": MARKET_LABELS,
        "kinds": SECTOR_KIND_LABELS,
        "q": name,
        "kind": kind,
        "ranking": ranking,
        "benchmark": next(
            (item.name for item in queries.indices(session, selected) if item.code == benchmark),
            benchmark,
        ),
        "skip_reason": ranking.skip_note.removeprefix(leading.SKIP_PREFIX),
        # 수익률도 일간 값도 없으면 섹터 수집이 아직 한 번도 끝나지 않은 것이다
        "has_values": any(
            row.change_pct is not None or any(value is not None for value in row.returns)
            for row in ranking.rows
        ),
        "leaders": leaders,
        "exited": exited,
        "stocks": queries.leading_stocks(session, selected, ranking.day) if leaders else {},
        "scores": {row.group_id: row.score for row in ranking.rows},
        "rows": [
            row
            for row in ranking.rows
            if (not kind or row.kind == kind) and name.lower() in row.name.lower()
        ],
        "history": queries.leading_history(session, selected),
    }
    return render(request, session, "sectors.html", context)


@router.get("/sectors/{group_id}")
def sector_detail(
    group_id: GroupId, request: Request, session: Annotated[Session, Depends(get_session)]
) -> HTMLResponse:
    found = queries.sector_group(session, group_id)
    if found is None:
        raise HTTPException(404, f"섹터 그룹을 찾지 못했습니다: {group_id}")
    group = found.group
    ranking = leading.ranking(session, Market(group.market))
    # 꺼진 그룹은 전체 순위에 없다. 점수와 자격 없이 저장된 수익률만 보여 준다
    row = next((item for item in ranking.rows if item.group_id == group_id), None)
    points = queries.sector_returns(session, group_id)
    if row is not None:
        returns = row.returns
        qualification = f"주도 {row.rank}위" if row.selected else row.reason or "-"
    else:
        last = points[-1][1] if points and points[-1][0] == ranking.day else {}
        returns = tuple(last.get(period) for period in ranking.periods)
        qualification = "꺼짐"
    history = queries.sector_history(session, group_id)
    members = queries.sector_members(session, group, ranking.day)
    context = {
        "active": "sectors",
        "group": group,
        "found": found,
        "market_label": MARKET_LABELS[Market(group.market)],
        "kind_label": SECTOR_KIND_LABELS.get(group.kind, group.kind),
        "day": ranking.day,
        "periods": ranking.periods,
        "row": row,
        "returns": returns,
        "qualification": qualification,
        # 기준일에 주도 섹터면 그날의 판정 행(순위, 상태, 연속 일수)이다. 기준일을 판정하지 못했으면
        # 앞선 판정일의 배지를 기준일 옆에 적지 않는다
        "leader": history[0]
        if found.is_leading and history and history[0].date == ranking.day
        else None,
        # 차트는 수익률 이력이 이틀 치 이상일 때만 그린다
        "has_chart": len(points) >= 2,
        "members": members,
        # 테마만 전 종목의 값을 적는다. 그 밖의 그룹은 주도주만 값이 있다
        "all_values": group.kind == SectorGroupKind.THEME,
        # 거래대금의 단위(열 제목)를 정할 통화. 한 그룹의 종목은 통화가 같다
        "currency": members[0].symbol.currency if members else None,
        "history": history,
    }
    return render(request, session, "sector.html", context)


def _parse_day(value: str) -> dt.date:
    parsed = parse_date(value)
    if parsed is None:
        raise HTTPException(400, f"날짜 형식이 올바르지 않습니다: {value}")
    return parsed


@router.get("/briefing")
def briefing(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    market: str = Market.KR,
    date: str = "",
) -> HTMLResponse:
    selected = parse_market(market)
    wanted = _parse_day(date) if date else None
    days = queries.briefing_days(session, selected)
    # 날짜를 주지 않으면 가장 최근에 저장된 날짜다
    day = wanted or (days[-1] if days else None)
    context = {
        "active": "briefing",
        "market": selected,
        "markets": MARKET_LABELS,
        "day": day,
        "has_days": bool(days),
        # 날짜 이동은 브리핑이 저장된 앞뒤 날짜다. 없는 날짜에서는 가장 가까운 앞뒤 날짜가 된다
        "previous": max((item for item in days if day and item < day), default=None),
        "following": min((item for item in days if day and item > day), default=None),
        "briefing": None,
    }
    stored = queries.market_briefing(session, selected, day) if day in days else None
    if day is None or stored is None:
        # 저장된 브리핑이 하나도 없으면 안내만, 저장되지 않은 날짜를 물으면 404다
        return render(request, session, "briefing.html", context, 404 if wanted else 200)
    context.update(_briefing_sections(session, selected, day, stored))
    return render(request, session, "briefing.html", context)


def _briefing_sections(
    session: Session, market: Market, day: dt.date, stored: MarketBriefing
) -> dict[str, Any]:
    """지난 브리핑의 구역별 재료. 메시지(`briefing.py`)와 같은 조회를 지금 저장된 값으로 쓴다."""
    # 이벤트와 실적 발표의 기준일은 브리핑을 만든 날(한국 날짜)이다
    base = stored.created_at.astimezone(KST).date()
    event_days = settings.get(session, "event.briefing_days")
    until = base + dt.timedelta(days=event_days)
    watch = queries.watchlist(session, market)
    stocks = {symbol.id: symbol for symbol in watch if symbol.kind == SymbolKind.STOCK}
    leaders, exited = queries.leading_sectors(session, market, day)
    # 실적 발표일은 미국 종목만 받는다
    upcoming = queries.next_earnings(session, list(stocks), base) if market == Market.US else {}
    # 신규 공시는 브리핑 날짜의 현지 0시부터 다음 날 현지 0시 전까지 접수된 것이다
    zone = MARKET_ZONES[market]
    start = dt.datetime.combine(day, dt.time.min, zone)
    end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time.min, zone)
    summaries = queries.news_summaries(session, list(stocks), day)
    return {
        "briefing": stored,
        "periods": settings.get(session, "leading.periods"),
        "indices": queries.quotes(session, queries.indices(session, market), day),
        # 시장 수급은 국장만 받는다. (지수 코드, 수급 행)
        "flows": list(queries.market_flows(session, market, day).items())
        if market == Market.KR
        else None,
        "leaders": leaders,
        "exited": exited,
        "stocks": queries.leading_stocks(session, market, day) if leaders else {},
        "strong": leading.strong_sectors(session, market, day),
        "macro_stats": queries.briefing_macro(session, market, day),
        "event_days": event_days,
        "event_base": base,
        "events": queries.key_events(session, base, until),
        # 그 날짜의 일봉이 있는 관심종목만 싣는다. 등락률이 높은 순이고 등락률이 없으면 뒤다
        "quotes": sorted(
            (quote for quote in queries.quotes(session, watch, day) if quote.date == day),
            key=lambda quote: (quote.change_pct is None, -(quote.change_pct or 0)),
        ),
        # (종목, 실적 이벤트). 이벤트와 같은 기간이고 날짜순이다
        "earnings": sorted(
            (
                (stocks[symbol_id], event)
                for symbol_id, event in upcoming.items()
                if event.date <= until
            ),
            key=lambda item: (item[1].date, item[0].name),
        ),
        "disclosures": queries.disclosures_between(session, market, start, end),
        # (종목, 요약, (분위기 글자, 색)). 관심종목의 순서다
        "news": [
            (symbol, summaries[symbol_id], SENTIMENT_LABELS.get(summaries[symbol_id].sentiment))
            for symbol_id, symbol in stocks.items()
            if symbol_id in summaries
        ],
    }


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
