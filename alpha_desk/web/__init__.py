"""웹 화면. 라우트가 함께 쓰는 세션과 화면 그리기를 둔다."""

import datetime as dt
from collections.abc import Iterator
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Annotated, Any

from fastapi import Path as PathParam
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


def format_date(value: dt.date | None) -> str:
    """날짜를 `26/12/24`로 적는다. 화면의 날짜 모양은 여기서만 정한다."""
    return "-" if value is None else f"{value:%y/%m/%d}"


def format_kst(value: dt.datetime | None) -> str:
    """UTC 시각을 한국시간 `26/12/24 18:04`로 적는다."""
    if value is None:
        return "-"
    local = value.astimezone(KST)
    return f"{format_date(local)} {local:%H:%M}"


def format_duration(run: CollectRun) -> str:
    """끝난 시각에서 시작 시각을 뺀 걸린 시간."""
    if run.finished_at is None:
        return "-"
    minutes, seconds = divmod(int((run.finished_at - run.started_at).total_seconds()), 60)
    return f"{minutes}분 {seconds}초" if minutes else f"{seconds}초"


WEEKDAYS = "월화수목금토일"
WON_PER_EOK = 100_000_000
MILLION = 1_000_000
# 실적 표의 금액 단위. 원화는 억 원, 달러는 백만 달러다
AMOUNT_UNITS = {"KRW": "억 원", "USD": "백만 달러"}


def format_day(value: dt.date | None) -> str:
    """날짜를 `26/12/24 (목)`처럼 요일과 함께 적는다."""
    return "-" if value is None else f"{format_date(value)} ({WEEKDAYS[value.weekday()]})"


def price_precision(symbol: Symbol) -> int:
    """가격의 소수 자릿수. 원화 종목은 0, 달러 종목과 지수는 2다. 차트의 축도 이 값을 쓴다."""
    return 0 if symbol.kind != SymbolKind.INDEX and symbol.currency == "KRW" else 2


def round_half_up(value: float, digits: int = 0) -> Decimal:
    """표시용 반올림. 파이썬의 짝수 반올림과 달리 0.5를 0에서 먼 쪽으로 올린다(사사오입).

    반올림한 값이 0이면 부호를 뗀다(`-0.00`으로 적지 않는다).
    """
    rounded = Decimal(str(value)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return rounded if rounded else abs(rounded)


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


def format_multiple(value: float | None) -> str:
    """PER, PBR. `14.20배`처럼 소수 둘째 자리까지 쓴다."""
    return "-" if value is None else f"{round_half_up(value, 2):,.2f}배"


def format_percent(value: float | None) -> str:
    """ROE처럼 변화가 아닌 비율(%). 양수에 부호를 붙이지 않고 소수 둘째 자리까지 쓴다."""
    return "-" if value is None else f"{round_half_up(value, 2):,.2f}%"


def to_amount_unit(value: int, currency: str | None) -> int:
    """재무 금액을 표의 단위로 반올림한다. 원화는 억, 그 밖의 통화는 백만이다."""
    unit = WON_PER_EOK if currency == "KRW" else MILLION
    return int((Decimal(value) / unit).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def format_amount(value: int | None, currency: str | None) -> str:
    """재무 금액. 쉼표를 넣은 정수이며 음수에만 부호를 붙인다. 단위는 구역 제목에 적는다."""
    return "-" if value is None else f"{to_amount_unit(value, currency):,}"


def format_trade_amount(value: int | None, currency: str | None) -> str:
    """거래대금. 재무 금액과 같은 단위로 적되, 0보다 크지만 반올림하면 0인 값은 `1 미만`이다."""
    text = format_amount(value, currency)
    return "1 미만" if value and value > 0 and text == "0" else text


def amount_negative(value: int | None, currency: str | None) -> bool:
    """재무 금액을 적자 색으로 칠할지. 글자와 어긋나지 않도록 표에 적는 값으로 정한다."""
    return value is not None and to_amount_unit(value, currency) < 0


def amount_unit(currency: str | None) -> str:
    """실적 표의 금액 단위 이름."""
    return AMOUNT_UNITS.get(currency or "", f"백만 {currency}")


def format_kst_date(value: dt.datetime | None) -> str:
    """UTC 시각을 한국시간의 날짜 `26/12/24`로 적는다."""
    return "-" if value is None else format_date(value.astimezone(KST))


def is_http_url(value: str | None) -> bool:
    """링크로 걸어도 되는 주소인지. 외부에서 받은 주소는 `http`, `https`만 링크로 만든다."""
    return (value or "").lower().startswith(("http://", "https://"))


def format_macro_value(value: float | None) -> str:
    """거시지표의 값. 쉼표를 넣고 소수 둘째 자리까지 쓴다. 단위는 옆에 따로 적는다."""
    return "-" if value is None else f"{round_half_up(value, 2):,.2f}"


def format_macro_change(stat: queries.MacroStat) -> str:
    """거시지표의 변화. 금리와 `yoy` 지표는 `+0.25%p`, 나머지는 `+0.82%`처럼 쓴다."""
    text = format_pct(stat.change)
    return f"{text}p" if stat.in_points and stat.change is not None else text


def format_month(value: dt.date | None) -> str:
    """월간 값의 기준 달을 `26/11`로 적는다."""
    return "-" if value is None else f"{value:%y/%m}"


def format_days_left(days: int) -> str:
    """이벤트까지 남은 일수. 오늘은 `오늘`, 그 밖은 `D-3`처럼 쓴다."""
    return "오늘" if days == 0 else f"D-{days}"


TEMPLATES.env.filters["macro_value"] = format_macro_value
TEMPLATES.env.filters["macro_change"] = format_macro_change
TEMPLATES.env.filters["month"] = format_month
TEMPLATES.env.filters["days_left"] = format_days_left
TEMPLATES.env.filters["multiple"] = format_multiple
TEMPLATES.env.filters["percent"] = format_percent
TEMPLATES.env.filters["amount"] = format_amount
TEMPLATES.env.filters["trade_amount"] = format_trade_amount
TEMPLATES.env.filters["amount_negative"] = amount_negative
TEMPLATES.env.filters["amount_unit"] = amount_unit
TEMPLATES.env.filters["date"] = format_date
TEMPLATES.env.filters["kst_date"] = format_kst_date
TEMPLATES.env.tests["http_url"] = is_http_url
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
# 주소로 받는 섹터 그룹 id. SQLite 정수 범위를 넘는 값은 조회에서 오류가 나므로 검증에서 막는다
SQLITE_INT_MAX = 2**63 - 1
GroupId = Annotated[int, PathParam(ge=-SQLITE_INT_MAX, le=SQLITE_INT_MAX)]


def get_session(request: Request) -> Iterator[Session]:
    """요청 하나 동안 쓰는 세션."""
    with request.app.state.session_factory() as session:
        yield session


def current_time() -> dt.datetime:
    """지금 시각(UTC). 시각에 따라 달라지는 화면이 의존성으로 받아 테스트에서 고정한다."""
    return dt.datetime.now(dt.UTC)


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
