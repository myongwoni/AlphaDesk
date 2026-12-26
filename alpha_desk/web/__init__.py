"""웹 화면. 라우트가 함께 쓰는 세션과 화면 그리기를 둔다."""

import datetime as dt
from collections.abc import Iterator
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from alpha_desk import __version__, queries
from alpha_desk.domain import SymbolKind
from alpha_desk.models import CollectRun, Symbol
from alpha_desk.scheduler import KST

WEB_DIR = Path(__file__).parent
TEMPLATES = Jinja2Templates(directory=WEB_DIR / "templates")
TEMPLATES.env.globals["version"] = __version__


def format_kst(value: dt.datetime | None) -> str:
    """UTC 시각을 한국시간 `월-일 시:분`으로 적는다."""
    return "-" if value is None else f"{value.astimezone(KST):%m-%d %H:%M}"


def format_duration(run: CollectRun) -> str:
    """끝난 시각에서 시작 시각을 뺀 걸린 시간."""
    if run.finished_at is None:
        return "-"
    minutes, seconds = divmod(int((run.finished_at - run.started_at).total_seconds()), 60)
    return f"{minutes}분 {seconds}초" if minutes else f"{seconds}초"


WEEKDAYS = "월화수목금토일"
WON_PER_EOK = 100_000_000


def format_day(value: dt.date | None) -> str:
    """날짜를 `2026-12-24 (목)`처럼 요일과 함께 적는다."""
    return "-" if value is None else f"{value:%Y-%m-%d} ({WEEKDAYS[value.weekday()]})"


def price_precision(symbol: Symbol) -> int:
    """가격의 소수 자릿수. 원화 종목은 0, 달러 종목과 지수는 2다. 차트의 축도 이 값을 쓴다."""
    return 0 if symbol.kind != SymbolKind.INDEX and symbol.currency == "KRW" else 2


def round_half_up(value: float, digits: int = 0) -> Decimal:
    """표시용 반올림. 파이썬의 짝수 반올림과 달리 0.5를 0에서 먼 쪽으로 올린다(사사오입)."""
    return Decimal(str(value)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)


def to_eok(value: int) -> int:
    """원화 금액을 억 단위 정수로 반올림한다."""
    return int((Decimal(value) / WON_PER_EOK).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def format_price(value: float | None, symbol: Symbol) -> str:
    """가격. 원화 종목은 쉼표를 넣은 정수, 달러 종목과 지수는 소수 둘째 자리다."""
    if value is None:
        return "-"
    digits = price_precision(symbol)
    return f"{round_half_up(value, digits):,.{digits}f}"


def format_pct(value: float | None) -> str:
    """비율(%). 부호를 붙여 소수 둘째 자리까지 쓴다. 0은 부호 없이 쓴다."""
    if value is None:
        return "-"
    rounded = round_half_up(value, 2)
    return "0.00%" if rounded == 0 else f"{rounded:+.2f}%"


def format_change(quote: queries.Quote) -> str:
    """전일 대비 금액과 등락률. `▲ 1,600 (+0.39%)`, `▼ 2.84 (-0.31%)`처럼 쓴다.

    금액은 가격과 같은 자릿수로 쓰고, 반올림한 금액이 0이면 기호를 붙이지 않는다.
    등락률을 내지 못하면(직전 봉이 없거나 직전 종가가 0) `-`다.
    """
    if quote.change is None or quote.change_pct is None:
        return "-"
    digits = price_precision(quote.symbol)
    amount = round_half_up(quote.change, digits)
    mark = "" if amount == 0 else "▲ " if amount > 0 else "▼ "
    return f"{mark}{abs(amount):,.{digits}f} ({format_pct(quote.change_pct)})"


def format_volume(value: int | None) -> str:
    """거래량. 쉼표를 넣은 정수로 쓴다."""
    return "-" if value is None else f"{value:,}"


def format_ratio(value: float | None) -> str:
    """배수. `2.3배`처럼 소수 첫째 자리까지 쓴다."""
    return "-" if value is None else f"{round_half_up(value, 1):.1f}배"


def format_eok(value: int | None) -> str:
    """원화 금액을 부호를 붙인 억 단위 정수로 쓴다. 단위는 열 제목에 적는다."""
    if value is None:
        return "-"
    eok = to_eok(value)
    return "0" if eok == 0 else f"{eok:+,}"


def direction(value: float | None, digits: int = 2) -> str:
    """방향 표시에 쓰는 CSS 클래스. 상승은 빨강(`up`), 하락은 파랑(`down`)이다.

    글자와 색이 어긋나지 않도록 화면에 적는 자릿수로 반올림한 값으로 정한다.
    """
    rounded = None if value is None else round_half_up(value, digits)
    if rounded is None or rounded == 0:
        return "flat"
    return "up" if rounded > 0 else "down"


def eok_direction(value: int | None) -> str:
    """억 단위로 적는 금액의 방향. 억으로 반올림한 값이 0이면 `flat`이다."""
    return direction(None if value is None else to_eok(value), 0)


def change_direction(quote: queries.Quote) -> str:
    """전일 대비 줄의 방향. 기호와 색이 어긋나지 않도록 화면에 적는 금액으로 정한다."""
    if quote.change_pct is None:
        return "flat"
    return direction(quote.change, price_precision(quote.symbol))


TEMPLATES.env.filters["kst"] = format_kst
TEMPLATES.env.filters["duration"] = format_duration
TEMPLATES.env.filters["day"] = format_day
TEMPLATES.env.filters["price"] = format_price
TEMPLATES.env.filters["pct"] = format_pct
TEMPLATES.env.filters["change"] = format_change
TEMPLATES.env.filters["change_direction"] = change_direction
TEMPLATES.env.filters["volume"] = format_volume
TEMPLATES.env.filters["ratio"] = format_ratio
TEMPLATES.env.filters["eok"] = format_eok
TEMPLATES.env.filters["direction"] = direction
TEMPLATES.env.filters["eok_direction"] = eok_direction

ERROR_TITLES = {400: "잘못된 요청", 403: "허용되지 않은 요청", 404: "없는 주소", 500: "서버 오류"}


def get_session(request: Request) -> Iterator[Session]:
    """요청 하나 동안 쓰는 세션."""
    with request.app.state.session_factory() as session:
        yield session


def render(
    request: Request,
    session: Session,
    template: str,
    context: dict[str, Any],
    status_code: int = 200,
) -> HTMLResponse:
    """화면을 그린다. 메뉴의 수집 상태 표시에 쓸 값을 함께 넘긴다."""
    collect_failed = queries.failed_job_count(session, request.app.state.scheduler.jobs)
    return TEMPLATES.TemplateResponse(
        request, template, {**context, "collect_failed": collect_failed}, status_code=status_code
    )


def render_error(request: Request, status_code: int, message: str) -> HTMLResponse:
    """오류 화면을 그린다. DB가 원인일 수 있으므로 수집 상태는 조회하지 않는다."""
    context = {
        "title": ERROR_TITLES.get(status_code, "오류"),
        "status_code": status_code,
        "message": message,
        "collect_failed": None,
    }
    return TEMPLATES.TemplateResponse(request, "error.html", context, status_code=status_code)
