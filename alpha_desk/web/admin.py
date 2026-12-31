"""관리 화면. 값을 바꾸는 요청은 POST로 받고 `Origin`을 확인한 뒤 303으로 돌아간다."""

import datetime as dt
import logging
import re
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Annotated, Any, cast
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import Field, create_model
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from alpha_desk import alerts, queries, routing, settings
from alpha_desk.adapters.discord import webhook_token
from alpha_desk.collectors import IDENTIFIER_COLUMNS
from alpha_desk.collectors.events import (
    EARNINGS_SOURCE,
    HORIZON_DAYS,
    MANUAL_SOURCE,
    disable_overlapped,
)
from alpha_desk.config import Config
from alpha_desk.domain import (
    AdapterError,
    AlertKind,
    Company,
    DataKind,
    EventCategory,
    Importance,
    LoadStatus,
    Market,
    RunStatus,
    SectorGroupKind,
    SymbolKind,
)
from alpha_desk.models import Event, SectorDaily, SectorGroup, SectorMember, SectorReturn, Symbol
from alpha_desk.ports import CompanySource
from alpha_desk.scheduler import KST
from alpha_desk.web import (
    SQLITE_INT_MAX,
    GroupId,
    current_time,
    format_date,
    get_session,
    render,
)
from alpha_desk.web.pages import (
    CATEGORY_LABELS,
    DATE_PATTERN,
    MARKET_LABELS,
    REGION_LABELS,
    SECTOR_KIND_LABELS,
    SOURCE_LABELS,
    parse_date,
    parse_market,
    parse_sector_kind,
    parse_sector_query,
)

logger = logging.getLogger(__name__)

CODE_PATTERNS = {
    Market.KR: (re.compile(r"[0-9A-Z]{6}"), "국장 코드는 영숫자 6자리입니다"),
    Market.US: (re.compile(r"[0-9A-Z.\-]{1,10}"), "미장 코드는 영문·숫자·.·-로 1~10자입니다"),
}
CURRENCIES = {Market.KR: "KRW", Market.US: "USD"}
# 기업 식별자의 형식. 미국 CIK는 저장할 때 10자리로 0을 채운다
IDENTIFIER_PATTERNS = {
    Market.KR: (re.compile(r"[0-9]{8}"), "DART 고유번호는 숫자 8자리입니다"),
    Market.US: (re.compile(r"[0-9]{1,10}"), "SEC CIK는 숫자 1~10자리입니다"),
}
CIK_DIGITS = 10
# 화면에서 등록할 수 있는 종류. 지수는 초기 데이터로만 넣는다
KIND_LABELS = {SymbolKind.STOCK: "주식", SymbolKind.ETF: "ETF"}
# 주식을 등록하면 함께 실행하는 작업. 작업 표(`scheduler.JOBS`)의 이름과 같다
DISCLOSURE_JOBS = {Market.KR: "disclosures_kr", Market.US: "disclosures_us"}
FINANCIALS_JOB = "financials"
NAME_MAX_LENGTH = 50
ALIASES_KEY = "news.aliases"
ALIAS_MIN_LENGTH = 2
ALIAS_MAX_LENGTH = 40
ALIAS_MAX_COUNT = 10
ALIAS_INPUT_LIMIT = 500  # 별칭 입력 칸 전체의 최대 글자 수. 넘으면 나누기 전에 거절한다
# 결과 표시: (문구, 배지 종류)
STATUS_BADGES = {
    RunStatus.RUNNING: ("실행 중", "warn"),
    RunStatus.SUCCESS: ("성공", "ok"),
    RunStatus.FAILED: ("실패", "fail"),
    RunStatus.SKIPPED: ("건너뜀", ""),
}
LOAD_BADGES = {
    LoadStatus.DONE: ("완료", "ok"),
    LoadStatus.LOADING: ("적재 중", "warn"),
    LoadStatus.FAILED: ("실패", "fail"),
    LoadStatus.WAITING: ("대기", ""),
}
# 이벤트 목록의 기간. 기본은 오늘부터 수집이 맞추는 범위까지이고, 고르면 더 멀리나 지난 것도 싣는다
EVENT_PAST_DAYS = 30
EVENT_YEAR_DAYS = 365
PERIOD_UPCOMING, PERIOD_YEAR, PERIOD_PAST, PERIOD_ALL = "upcoming", "year", "past", "all"
EVENT_PERIODS = {
    PERIOD_UPCOMING: f"앞으로 {HORIZON_DAYS}일",
    PERIOD_YEAR: "앞으로 1년",
    PERIOD_PAST: f"지난 것 포함 (지난 {EVENT_PAST_DAYS}일부터)",
    PERIOD_ALL: "전체",
}
# 직접 등록할 수 있는 분류. 실적 발표는 수집만 넣는다(M6)
MANUAL_CATEGORIES = {
    value: label for value, label in CATEGORY_LABELS.items() if value != EventCategory.EARNINGS
}
IMPORTANCE_LABELS = {Importance.HIGH: "핵심 ★", Importance.NORMAL: "일반"}
EVENT_TITLE_MAX_LENGTH = 100
EVENT_NOTE_MAX_LENGTH = 200
# 알림 채널: (어댑터 이름, 화면 이름, 필요한 설정 항목). 항목 이름을 대문자로 쓰면 환경변수 이름이다
ALERT_CHANNELS = (
    ("telegram", "텔레그램", ("telegram_bot_token", "telegram_chat_id")),
    ("discord", "디스코드", ("discord_webhook_url",)),
)
ALERT_KIND_LABELS = {
    AlertKind.DISCLOSURE: "공시",
    AlertKind.MOVE: "급등락",
    AlertKind.FORMAT_CHANGED: "형식 변경",
    AlertKind.BRIEFING: "브리핑",
}
TRIAL_CAUSE_MAX_LENGTH = 100  # 시험 발송 결과에 적는 실패 원인의 길이
# 섹터 그룹. 종류 이름과 종류·검색어 풀기는 조회 화면의 것(`pages.SECTOR_KIND_LABELS`)을 함께 쓴다
SECTOR_STATES = {"on": "켜진 것만", "off": "꺼진 것만"}
# 구성을 편집할 수 있는 종류. 테마의 구성은 수집이 정한다
EDITABLE_KINDS = (SectorGroupKind.ETF, SectorGroupKind.CUSTOM)
GROUP_MEMBER_MAX = 30
GROUP_CODES_INPUT_LIMIT = 500  # 종목 코드 입력 칸 전체의 최대 글자 수. 넘으면 나누기 전에 거절한다
BULK_ACTIONS = {"on": "켰습니다", "off": "껐습니다"}
BULK_MAX_COUNT = 500
GROUP_ID_PATTERN = re.compile(r"[0-9]{1,9}")
# 시장별 재계산 작업의 이름. 작업 표(`scheduler.JOBS`)의 이름과 같다
REJUDGE_JOBS = {Market.KR: "rejudge_kr", Market.US: "rejudge_us"}
BUSY_MESSAGE = "수집이 도는 중입니다. 끝난 뒤 다시 하세요"
NEXT_JUDGE_NOTE = "다음 판정부터 적용됩니다"
RETRY_MESSAGE = "그 사이 다른 작업이 같은 종목이나 그룹을 저장했습니다. 다시 시도하세요"
REJUDGE_NOTE = " · 지난 판정에 반영하려면 기준 화면에서 다시 계산하세요"
MEMBERS_SAVED_NOTE = "새 종목의 일봉과 그룹 값은 다음 정기 수집에서 채웁니다" + REJUDGE_NOTE
# 대표 ETF 그룹의 값은 ETF 일봉에서 나오므로 후보를 바꿔도 다시 채울 그룹 값이 없다
CANDIDATES_SAVED_NOTE = "새 종목의 일봉은 다음 정기 수집에서 받습니다" + REJUDGE_NOTE
# 기준 화면의 구역과 칸: (구역 이름, ((폼 항목 이름, 칸 이름), ...)). 폼 항목 이름은 설정 키와
# 같고, 시장별 목록인 `briefing.macro`만 뒤에 시장을 붙인다. 형과 범위는 `settings.EDITABLE`이다
MACRO_KEY = "briefing.macro"
SETTING_SECTIONS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "주도 섹터",
        (
            ("leading.top_n", "신규 진입 순위"),
            ("leading.keep_rank", "유지 순위"),
            ("leading.candidate_count", "겹침 제거 후보 수"),
            ("leading.min_members", "테마 최소 구성 종목 수"),
            ("leading.overlap_pct", "겹침으로 보는 비율 (%)"),
            ("leading.stock_pool", "주도주 후보 수 (수익률 상위)"),
            ("leading.stocks_per_sector", "섹터마다 주도주 수"),
            ("strong.top_n", "당일 강세 섹터 수"),
        ),
    ),
    (
        "브리핑",
        (
            ("briefing.news_per_symbol", "AI에 보내는 종목별 뉴스 수"),
            ("event.briefing_days", "이벤트를 싣는 기간 (일)"),
            (f"{MACRO_KEY}.{Market.KR}", "국장 거시지표 코드"),
            (f"{MACRO_KEY}.{Market.US}", "미장 거시지표 코드"),
        ),
    ),
    (
        "거시지표 화면",
        (
            ("event.upcoming_days", "다가오는 이벤트 기간 (일)"),
            ("event.past_days", "지난 이벤트 기간 (일)"),
        ),
    ),
    (
        "알림",
        (
            ("alert.move_pct", "급등락 기준 (%)"),
            ("alert.disclosure_max_age_hours", "공시 알림 기한 (시간)"),
            ("alert.table_emoji", "표에 방향 이모지 붙이기"),
        ),
    ),
)
SETTING_LABELS = {name: label for _, fields in SETTING_SECTIONS for name, label in fields}
MACRO_FIELDS = {f"{MACRO_KEY}.{market}": market for market in Market}  # 폼 항목 이름 → 시장
# 함께 지켜야 하는 조건: 앞의 값이 뒤의 값보다 크면 안 된다
ORDERED_SETTINGS = (
    ("leading.top_n", "leading.keep_rank"),
    ("leading.keep_rank", "leading.candidate_count"),
    ("leading.stocks_per_sector", "leading.stock_pool"),
)
SETTING_INT_PATTERN = re.compile(r"[0-9]{1,6}")
SETTING_DECIMAL_PATTERN = re.compile(r"[0-9]{1,6}(\.[0-9]{1,2})?")
SETTING_TEXT_LIMIT = 200  # 기준 칸 하나의 최대 글자 수
REJUDGE_START_LIMIT = 20  # 틀린 시작일을 화면에 되돌려 적는 길이
# 기준 저장의 폼. 항목 이름에 점이 있어 함수 인자로 받을 수 없으므로 별칭을 단 모델로 받는다.
# 거시지표 칸은 목록으로 받는다. 글자로 받으면 빈 값으로 온 칸(빈 목록으로 저장)과 요청에 없는
# 칸(바꾸지 않음)을 FastAPI가 똑같이 기본값으로 채워 구분할 수 없다
SettingsForm = create_model(
    "SettingsForm",
    **{
        name.replace(".", "_"): (list[str] | None, Field(None, alias=name))
        if name in MACRO_FIELDS
        else (str, Field("", alias=name))
        for name in SETTING_LABELS
    },
)


@dataclass(frozen=True)
class SectorFilter:
    """섹터 그룹 목록을 거른 조건. 저장한 뒤에도 같은 목록으로 돌아가도록 요청마다 들고 다닌다."""

    market: Market
    q: str = ""
    kind: str = ""
    state: str = ""

    def query(self, **more: str) -> str:
        """이 조건으로 돌아가는 주소 인자. 빈 조건은 뺀다."""
        values = {"market": self.market.value, "q": self.q, "kind": self.kind, "state": self.state}
        return urlencode({key: value for key, value in {**values, **more}.items() if value})


@dataclass(frozen=True)
class ChannelState:
    """알림 채널 하나의 설정 상태. 환경변수의 값은 담지 않는다."""

    name: str  # 어댑터 이름
    label: str
    variables: list[tuple[str, bool]]  # (환경변수 이름, 있는지)
    problems: list[str]  # 미설정인 이유. 비어 있으면 설정된 것이다

    @property
    def ready(self) -> bool:
        return not self.problems


def check_origin(request: Request) -> None:
    """요청이 온 주소가 `BASE_URL`과 다르거나 없으면 막는다."""
    origin = request.headers.get("origin")
    if origin is None or origin.rstrip("/") != request.app.state.config.base_url.rstrip("/"):
        raise HTTPException(
            403, f"허용되지 않은 주소에서 온 요청입니다: {origin or '(Origin 없음)'}"
        )


router = APIRouter(prefix="/admin")
SessionDep = Annotated[Session, Depends(get_session)]
OriginCheck = Depends(check_origin)


def _redirect(path: str, notice: str) -> RedirectResponse:
    return RedirectResponse(f"{path}?{urlencode({'notice': notice})}", status_code=303)


def _watchlist_page(
    request: Request,
    session: Session,
    notice: str | None = None,
    form: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
) -> HTMLResponse:
    symbols = queries.watch_symbols(session)
    running = request.app.state.scheduler.running_jobs()
    context = {
        "active": "admin",
        "tab": "watchlist",
        "markets": MARKET_LABELS,
        "kinds": KIND_LABELS,
        "symbols": symbols,
        "load_states": queries.load_states(session, symbols, running),
        "load_badges": LOAD_BADGES,
        "identifier_columns": IDENTIFIER_COLUMNS,
        "aliases": settings.get(session, ALIASES_KEY),
        "counts": {
            market: sum(symbol.market == market for symbol in symbols) for market in MARKET_LABELS
        },
        "notice": notice,
        "form": form or {},
        "errors": errors or {},
    }
    return render(request, session, "admin/watchlist.html", context, 400 if errors else 200)


def _find_company(session: Session, market: Market, code: str) -> Company | None:
    """종목 코드로 기업(이름과 식별자)을 찾는다. 찾지 못했거나 조회할 수 없으면 `None`이다.

    공시 수집과 같은 연결 설정의 어댑터를 쓴다. 미설정인 어댑터는 `route`가 뺀다.
    """
    for adapter in routing.route(session, DataKind.DISCLOSURES, market, SymbolKind.STOCK):
        if not hasattr(adapter, "company"):
            continue
        try:
            company = cast(CompanySource, adapter).company(market, code)
        except AdapterError as exc:
            # 등록 화면은 이름을 직접 넣으라고 안내하고, 원인은 여기에 남긴다
            logger.warning("기업 조회 %s:%s: %s 실패(%s)", market, code, adapter.name, exc)
            continue
        if company is not None:
            return company
    return None


def _identifier_error(market: Market, identifier: str) -> str | None:
    """식별자의 형식이 틀렸으면 그 이유, 맞으면 `None`이다."""
    pattern, reason = IDENTIFIER_PATTERNS[market]
    if not pattern.fullmatch(identifier):
        return reason
    if market == Market.US and int(identifier) == 0:
        return "SEC CIK는 0일 수 없습니다"
    return None


def _parse_aliases(text: str) -> tuple[list[str], str | None]:
    """쉼표로 나눈 별칭 목록과, 저장할 수 없으면 그 이유를 돌려준다.

    앞뒤 공백을 떼고, 빈 항목과 대소문자만 다른 중복은 버린다(먼저 적은 것을 남긴다).
    """
    if len(text) > ALIAS_INPUT_LIMIT:
        return [], f"별칭 입력은 {ALIAS_INPUT_LIMIT}자까지입니다"
    aliases: dict[str, str] = {}
    for alias in (part.strip() for part in text.split(",")):
        if alias:
            aliases.setdefault(alias.casefold(), alias)
    if any(not ALIAS_MIN_LENGTH <= len(alias) <= ALIAS_MAX_LENGTH for alias in aliases.values()):
        return [], f"별칭은 {ALIAS_MIN_LENGTH}~{ALIAS_MAX_LENGTH}자입니다"
    if len(aliases) > ALIAS_MAX_COUNT:
        return [], f"별칭은 종목당 {ALIAS_MAX_COUNT}개까지입니다"
    return list(aliases.values()), None


@router.get("")
def admin_home() -> RedirectResponse:
    return RedirectResponse("/admin/watchlist", status_code=303)


@router.get("/watchlist")
def watchlist(request: Request, session: SessionDep, notice: str | None = None) -> HTMLResponse:
    return _watchlist_page(request, session, notice=notice)


@router.post("/watchlist", dependencies=[OriginCheck], response_model=None)
def register_symbol(
    request: Request,
    session: SessionDep,
    market: Annotated[str, Form()] = "",
    code: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = SymbolKind.STOCK,
) -> HTMLResponse | RedirectResponse:
    code, name = code.strip().upper(), name.strip()
    errors: dict[str, str] = {}
    if kind not in KIND_LABELS:
        errors["kind"] = "종류를 고르세요"
    if market not in MARKET_LABELS:
        errors["market"] = "시장을 고르세요"
    else:
        pattern, reason = CODE_PATTERNS[Market(market)]
        if not pattern.fullmatch(code):
            errors["code"] = reason
    if len(name) > NAME_MAX_LENGTH:
        errors["name"] = f"이름은 1~{NAME_MAX_LENGTH}자입니다"
    form = {"market": market, "code": code, "name": name, "kind": kind}
    if errors:
        return _watchlist_page(request, session, form=form, errors=errors)

    selected = Market(market)
    symbol = session.scalar(select(Symbol).where(Symbol.market == selected, Symbol.code == code))
    if symbol is not None and symbol.kind == SymbolKind.INDEX:
        errors = {"code": "지수는 관심종목으로 등록할 수 없습니다"}
        return _watchlist_page(request, session, form=form, errors=errors)
    if symbol is not None and symbol.is_watch:
        return _redirect("/admin/watchlist", f"이미 등록된 종목입니다: {symbol.name} ({code})")
    # 관심종목이 아니던 종목(미장 초기 후보, 테마로 자동 등록된 종목)도 새 종목처럼 등록한다.
    # 표시만 켜면 식별자가 빈 채로 남는다. 종류는 이미 있는 종목의 것을 바꾸지 않는다
    if symbol is not None:
        kind = symbol.kind
    identifier = None
    if not name:
        # 이름을 비워 두면 종목 코드로 찾아 이름과 식별자를 채운다
        company = _find_company(session, selected, code)
        found = company.name.strip()[:NAME_MAX_LENGTH] if company is not None else ""
        # 찾지 못해도 이미 있는 종목은 있던 이름을 쓴다
        name = found or (symbol.name if symbol is not None else "")
        if not name:
            errors = {"name": "종목 코드로 이름을 찾지 못했습니다. 이름을 입력해 주세요"}
            return _watchlist_page(request, session, form=form, errors=errors)
        # 식별자는 공시와 재무를 받는 주식에만 둔다. ETF는 찾은 이름만 쓴다
        if found and kind == SymbolKind.STOCK and company.identifier:
            reason = _identifier_error(selected, company.identifier)
            if reason is None:
                identifier = company.identifier
            else:
                logger.warning(
                    "기업 조회 %s:%s: 받은 식별자를 저장하지 않음(%s: %s)",
                    selected,
                    code,
                    reason,
                    company.identifier,
                )
    if symbol is None:
        symbol = Symbol(
            market=selected, code=code, kind=SymbolKind(kind), currency=CURRENCIES[selected]
        )
        session.add(symbol)
    symbol.name, symbol.is_watch = name, True
    if identifier:
        setattr(symbol, IDENTIFIER_COLUMNS[selected], identifier)
    session.commit()
    notice = f"등록했습니다: {symbol.name} ({code})"
    # 과거 일봉을 바로 받는다. 주식이면 공시와 재무도 받는다.
    # 실행 중인 작업은 그 실행이 끝난 직후에 한 번 더 실행된다
    scheduler = request.app.state.scheduler
    # 섹터 수집과 판정은 하지 않는다(국장은 테마 전체를 다시 받는다)
    scheduler.run_now(queries.COLLECT_JOBS[selected], bars_only=True)
    if symbol.kind == SymbolKind.STOCK:
        scheduler.run_now(DISCLOSURE_JOBS[selected])
        # 재무는 방금 등록한 종목처럼 재무가 없는 종목만 받는다
        scheduler.run_now(FINANCIALS_JOB, only_new=True)
    return _redirect("/admin/watchlist", notice)


@router.post("/watchlist/{symbol_id}/toggle", dependencies=[OriginCheck])
def toggle_symbol(symbol_id: int, session: SessionDep) -> RedirectResponse:
    symbol = session.get(Symbol, symbol_id)
    # 지수는 관심종목 표에 나오지 않으므로 관심 표시가 켜져 있어도 받지 않는다
    if symbol is None or not symbol.is_watch or symbol.kind == SymbolKind.INDEX:
        raise HTTPException(404, f"관심종목이 아닙니다: {symbol_id}")
    symbol.is_active = not symbol.is_active
    session.commit()
    action = "켰습니다" if symbol.is_active else "껐습니다"
    return _redirect("/admin/watchlist", f"{action}: {symbol.name} ({symbol.code})")


@router.post("/watchlist/{symbol_id}/identifier", dependencies=[OriginCheck], response_model=None)
def save_identifier(
    symbol_id: int,
    request: Request,
    session: SessionDep,
    identifier: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    symbol = session.get(Symbol, symbol_id)
    # 지수는 공시와 재무를 받지 않으므로 식별자도 받지 않는다
    if symbol is None or not symbol.is_watch or symbol.kind == SymbolKind.INDEX:
        raise HTTPException(404, f"관심종목이 아닙니다: {symbol_id}")
    market = Market(symbol.market)
    entered = identifier.strip()
    column = IDENTIFIER_COLUMNS[market]
    identifier = entered
    reason = _identifier_error(market, entered) if entered else None
    # 한 회사의 두 종목(GOOG와 GOOGL)은 식별자가 같으므로 다른 종목이 쓰는 값도 받는다
    if entered and reason is None and market == Market.US:
        identifier = entered.zfill(CIK_DIGITS)
    if reason is not None:
        form = {"symbol_id": str(symbol.id), "identifier": entered}
        errors = {"identifier": f"{reason}: {symbol.name} ({symbol.code})"}
        return _watchlist_page(request, session, form=form, errors=errors)
    changed = bool(identifier) and identifier != getattr(symbol, column)
    setattr(symbol, column, identifier or None)  # 빈 값은 지운다
    session.commit()
    if changed and symbol.kind == SymbolKind.STOCK:
        # 식별자가 생기거나 바뀌었으니 그 회사의 공시와 재무를 바로 받는다
        scheduler = request.app.state.scheduler
        scheduler.run_now(DISCLOSURE_JOBS[market])
        scheduler.run_now(FINANCIALS_JOB, only_new=True)
    action = f"식별자를 저장했습니다({identifier})" if identifier else "식별자를 지웠습니다"
    return _redirect("/admin/watchlist", f"{action}: {symbol.name} ({symbol.code})")


@router.post("/watchlist/{symbol_id}/aliases", dependencies=[OriginCheck], response_model=None)
def save_aliases(
    symbol_id: int,
    request: Request,
    session: SessionDep,
    aliases: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    symbol = session.get(Symbol, symbol_id)
    # 뉴스는 주식만 수집하므로 ETF와 지수는 별칭도 받지 않는다
    if symbol is None or not symbol.is_watch or symbol.kind != SymbolKind.STOCK:
        raise HTTPException(404, f"별칭을 넣을 수 있는 관심종목이 아닙니다: {symbol_id}")
    parsed, reason = _parse_aliases(aliases)
    if reason is not None:
        form = {"symbol_id": str(symbol.id), "aliases": aliases.strip()[:ALIAS_INPUT_LIMIT]}
        errors = {"aliases": f"{reason}: {symbol.name} ({symbol.code})"}
        return _watchlist_page(request, session, form=form, errors=errors)
    # 이 종목의 항목만 바꾼다. 수집은 돌리지 않고 다음 `news` 실행부터 쓰인다
    saved = settings.get(session, ALIASES_KEY)
    key = f"{symbol.market}:{symbol.code}"
    if parsed:
        saved[key] = parsed
    else:
        saved.pop(key, None)  # 빈 값은 지운다
    settings.put(session, ALIASES_KEY, saved)
    session.commit()
    action = f"별칭을 저장했습니다({', '.join(parsed)})" if parsed else "별칭을 지웠습니다"
    return _redirect("/admin/watchlist", f"뉴스 {action}: {symbol.name} ({symbol.code})")


# --- 섹터 그룹 ---


def _sector_filter(market: str, q: str, kind: str, state: str) -> SectorFilter:
    """주소나 폼으로 받은 거르는 조건. 모르는 시장과 종류는 400이고, 모르는 상태는 전체로 본다.

    종류와 검색어는 섹터 화면(`/sectors`)과 같게 푼다.
    """
    return SectorFilter(
        parse_market(market),
        parse_sector_query(q),
        parse_sector_kind(kind),
        state if state in SECTOR_STATES else "",
    )


def _sectors_redirect(chosen: SectorFilter, notice: str) -> RedirectResponse:
    return RedirectResponse(f"/admin/sectors?{chosen.query(notice=notice)}", status_code=303)


def _is_busy(request: Request, market: Market) -> bool:
    """그 시장의 수집이나 재계산이 도는 중인지. 도는 동안에는 구성과 지난 판정을 바꾸지 않는다.

    받아 두고 아직 시작하지 않은 재계산도 도는 것으로 본다. 그 사이에 재계산을 또 받으면 시작일이
    다른 두 요청이 "처음부터" 한 번으로 합쳐진다.
    """
    scheduler = request.app.state.scheduler
    running = scheduler.running_jobs()
    rejudge = REJUDGE_JOBS[market]
    return (
        queries.COLLECT_JOBS[market] in running
        or rejudge in running
        or rejudge in scheduler.pending_jobs()
    )


def _editable_group(session: Session, group_id: int) -> queries.SectorGroupRow:
    """구성을 편집할 수 있는 그룹(대표 ETF, 사용자 정의). 없거나 테마면 404다."""
    row = queries.sector_group(session, group_id)
    if row is None or row.group.kind not in EDITABLE_KINDS:
        raise HTTPException(404, f"편집할 수 있는 섹터 그룹이 아닙니다: {group_id}")
    return row


def _sectors_page(
    request: Request,
    session: Session,
    chosen: SectorFilter,
    notice: str | None = None,
    form: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
    edit: dict[str, Any] | None = None,
    edit_errors: dict[str, str] | None = None,
    list_error: str | None = None,
) -> HTMLResponse:
    """섹터 그룹 화면. `form`은 만들기 칸에, `edit`는 편집 칸에 다시 채울 값이다."""
    everything = queries.sector_groups(session, chosen.market)
    rows = everything
    if chosen.q or chosen.kind or chosen.state:
        active = {"on": True, "off": False}.get(chosen.state)
        rows = queries.sector_groups(session, chosen.market, chosen.q, chosen.kind or None, active)
    members = queries.sector_members(session, edit["row"].group, None) if edit else []
    context = {
        "active": "admin",
        "tab": "sectors",
        "markets": MARKET_LABELS,
        "kinds": SECTOR_KIND_LABELS,
        "states": SECTOR_STATES,
        "chosen": chosen,
        "rows": rows,
        "total": len(everything),
        "on_count": sum(row.group.is_active for row in everything),
        "member_max": GROUP_MEMBER_MAX,
        "notice": notice,
        "form": form or {"market": chosen.market.value},
        "errors": errors or {},
        "edit": edit,
        "edit_errors": edit_errors or {},
        "members": members,
        "last_dates": queries.last_price_dates(session, [row.symbol.id for row in members]),
        "list_error": list_error,
    }
    failed = bool(errors or edit_errors or list_error)
    return render(request, session, "admin/sectors.html", context, 400 if failed else 200)


def _group_name_error(
    session: Session, market: Market, name: str, group_id: int | None
) -> str | None:
    """그룹 이름을 쓸 수 없으면 그 이유. 같은 시장의 다른 그룹과는 종류가 달라도 겹칠 수 없다."""
    if not 1 <= len(name) <= NAME_MAX_LENGTH:
        return f"그룹 이름은 1~{NAME_MAX_LENGTH}자입니다"
    others = select(SectorGroup.id).where(SectorGroup.market == market, SectorGroup.name == name)
    if group_id is not None:
        others = others.where(SectorGroup.id != group_id)
    if session.scalars(others).first() is not None:
        return f"같은 이름의 그룹이 이미 있습니다: {name}"
    return None


def _parse_codes(market: Market, text: str) -> tuple[list[str], str | None]:
    """쉼표나 줄바꿈으로 나눈 종목 코드 목록과, 받을 수 없으면 그 이유를 돌려준다.

    앞뒤 공백을 떼고 대문자로 바꾼다. 두 번 적은 코드는 한 번만 센다(먼저 적은 순서를 지킨다).
    """
    if len(text) > GROUP_CODES_INPUT_LIMIT:
        return [], f"종목 코드 입력은 {GROUP_CODES_INPUT_LIMIT}자까지입니다"
    pieces = (piece.strip().upper() for piece in re.split(r"[,\n]", text))
    codes = list(dict.fromkeys(piece for piece in pieces if piece))
    if not 1 <= len(codes) <= GROUP_MEMBER_MAX:
        return [], f"종목은 1~{GROUP_MEMBER_MAX}개입니다 (받은 것 {len(codes)}개)"
    pattern, reason = CODE_PATTERNS[market]
    wrong = [code for code in codes if not pattern.fullmatch(code)]
    if wrong:
        return [], f"{reason}: {', '.join(wrong)}"
    return codes, None


def _member_symbols(
    session: Session, market: Market, codes: list[str]
) -> tuple[list[Symbol], str | None]:
    """그 코드들의 종목(받은 순서)과, 하나라도 쓸 수 없으면 그 이유를 돌려준다.

    없는 종목은 기업 조회로 이름을 찾아 관심종목이 아닌 주식으로 만든다. 만든 종목은 세션에 넣지
    않고 돌려주므로, 못 찾은 코드가 있으면 아무것도 저장되지 않는다.
    """
    found = {
        symbol.code: symbol
        for symbol in session.scalars(
            select(Symbol).where(Symbol.market == market, Symbol.code.in_(codes))
        )
    }
    indices = [code for code in codes if code in found and found[code].kind == SymbolKind.INDEX]
    if indices:
        return [], f"지수는 구성 종목으로 넣을 수 없습니다: {', '.join(indices)}"
    # 꺼진 종목은 일봉을 수집하지 않아 그룹 값과 주도주에 쓸 수 없다
    inactive = [code for code in codes if code in found and not found[code].is_active]
    if inactive:
        return [], (
            f"꺼진 종목은 구성 종목으로 넣을 수 없습니다: {', '.join(inactive)}. "
            "아무것도 저장하지 않았습니다"
        )
    missing = []
    for code in codes:
        if code in found:
            continue
        company = _find_company(session, market, code)
        name = company.name.strip()[:NAME_MAX_LENGTH] if company is not None else ""
        if not name:
            missing.append(code)
            continue
        found[code] = Symbol(
            market=market,
            code=code,
            name=name,
            kind=SymbolKind.STOCK,
            currency=CURRENCIES[market],
            is_watch=False,
        )
    if missing:
        return [], (
            f"종목을 찾지 못했습니다: {', '.join(missing)}. ETF처럼 기업 목록에 없는 종목은 "
            "관심종목으로 먼저 등록하세요. 아무것도 저장하지 않았습니다"
        )
    return [found[code] for code in codes], None


@router.get("/sectors")
def sectors(
    request: Request,
    session: SessionDep,
    market: str = Market.KR,
    q: str = "",
    kind: str = "",
    state: str = "",
    edit: Annotated[int | None, Query(ge=-SQLITE_INT_MAX, le=SQLITE_INT_MAX)] = None,
    notice: str | None = None,
) -> HTMLResponse:
    chosen = _sector_filter(market, q, kind, state)
    values = None
    if edit is not None:
        row = _editable_group(session, edit)
        # 편집하는 그룹의 시장을 보여 준다(주소의 시장과 다를 수 있다)
        chosen = SectorFilter(Market(row.group.market), chosen.q, chosen.kind, chosen.state)
        codes = [member.symbol.code for member in queries.sector_members(session, row.group, None)]
        values = {"row": row, "name": row.group.name, "codes": ", ".join(codes)}
    return _sectors_page(request, session, chosen, notice=notice, edit=values)


@router.post("/sectors", dependencies=[OriginCheck], response_model=None)
def create_sector_group(
    request: Request,
    session: SessionDep,
    market: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
    codes: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    """사용자 정의 그룹을 켠 상태로 만든다. 틀린 칸이 하나라도 있으면 아무것도 저장하지 않는다."""
    name = name.strip()
    form = {"market": market, "name": name, "codes": codes[:GROUP_CODES_INPUT_LIMIT]}
    if market not in MARKET_LABELS:
        errors = {"market": "시장을 고르세요"}
        return _sectors_page(request, session, SectorFilter(Market.KR), form=form, errors=errors)
    selected = Market(market)
    chosen = SectorFilter(selected)
    if _is_busy(request, selected):
        errors = {"busy": BUSY_MESSAGE}
        return _sectors_page(request, session, chosen, form=form, errors=errors)
    errors = {}
    if reason := _group_name_error(session, selected, name, None):
        errors["name"] = reason
    parsed, reason = _parse_codes(selected, codes)
    if reason is not None:
        errors["codes"] = reason
    symbols: list[Symbol] = []
    if not errors:
        # 기업 조회는 다른 칸이 모두 맞을 때만 한다
        symbols, reason = _member_symbols(session, selected, parsed)
        if reason is not None:
            errors["codes"] = reason
    if errors:
        return _sectors_page(request, session, chosen, form=form, errors=errors)
    group = SectorGroup(market=selected, kind=SectorGroupKind.CUSTOM, name=name, is_active=True)
    try:
        session.add(group)
        session.add_all(symbols)
        session.flush()  # 그룹과 새 종목의 id를 받는다
        session.add_all(SectorMember(group_id=group.id, symbol_id=symbol.id) for symbol in symbols)
        session.commit()
    except IntegrityError as exc:
        # 확인한 뒤 저장하기 전에 다른 곳(수집)이 같은 종목이나 같은 이름의 그룹을 만든 경우다
        session.rollback()
        logger.warning("섹터 그룹 %s:%s 만들기 실패: %s", selected, name, exc.orig)
        errors = {"retry": RETRY_MESSAGE}
        return _sectors_page(request, session, chosen, form=form, errors=errors)
    notice = f"만들었습니다: {name} {len(symbols)}종목 · {MEMBERS_SAVED_NOTE}"
    return _sectors_redirect(chosen, notice)


# `/sectors/{group_id}`보다 먼저 둔다. 뒤에 두면 `bulk`를 그룹 번호로 읽으려다 400이 된다
@router.post("/sectors/bulk", dependencies=[OriginCheck], response_model=None)
def toggle_sector_groups(
    request: Request,
    session: SessionDep,
    ids: Annotated[list[str] | None, Form()] = None,
    action: Annotated[str, Form()] = "",
    market: Annotated[str, Form()] = "",
    q: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "",
    state: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    """고른 그룹을 한 번에 끄거나 켠다. 틀린 것이 하나라도 있으면 아무것도 바꾸지 않는다."""
    chosen = _sector_filter(market, q, kind, state)
    ids = ids or []
    groups: list[SectorGroup] = []
    error = None
    if action not in BULK_ACTIONS:
        error = "끄기와 켜기 가운데 하나를 고르세요"
    elif not 1 <= len(ids) <= BULK_MAX_COUNT:
        error = f"그룹을 1~{BULK_MAX_COUNT}개 고르세요 (고른 것 {len(ids)}개)"
    elif not all(GROUP_ID_PATTERN.fullmatch(group_id) for group_id in ids):
        error = "그룹 번호가 올바르지 않습니다"
    else:
        wanted = {int(group_id) for group_id in ids}
        groups = list(
            session.scalars(
                select(SectorGroup).where(
                    SectorGroup.market == chosen.market, SectorGroup.id.in_(wanted)
                )
            )
        )
        if len(groups) != len(wanted):
            error = f"{MARKET_LABELS[chosen.market]}의 그룹이 아닌 것이 섞여 있습니다"
    if error is not None:
        error += " · 아무것도 바꾸지 않았습니다"
        return _sectors_page(request, session, chosen, list_error=error)
    for group in groups:
        group.is_active = action == "on"
    session.commit()
    notice = f"{BULK_ACTIONS[action]}: {len(groups)}개 그룹 · {NEXT_JUDGE_NOTE}"
    return _sectors_redirect(chosen, notice)


@router.post("/sectors/{group_id}", dependencies=[OriginCheck], response_model=None)
def save_sector_group(
    group_id: GroupId,
    request: Request,
    session: SessionDep,
    name: Annotated[str, Form()] = "",
    codes: Annotated[str, Form()] = "",
    q: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "",
    state: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    """그룹의 이름(사용자 정의만)과 구성 종목을 저장한다. 구성은 받은 목록으로 바꾼다."""
    row = _editable_group(session, group_id)
    group = row.group
    market = Market(group.market)
    chosen = _sector_filter(market, q, kind, state)
    is_custom = group.kind == SectorGroupKind.CUSTOM
    name = name.strip()
    renamed = is_custom and name != group.name
    errors: dict[str, str] = {}
    if renamed:
        if reason := _group_name_error(session, market, name, group.id):
            errors["name"] = reason
    elif not is_custom and name and name != group.name:
        # 화면에 칸이 없으므로 다른 이름이 오면 막는다
        errors["name"] = "대표 ETF 그룹의 이름은 고칠 수 없습니다"
    current = {member.symbol.code for member in queries.sector_members(session, group, None)}
    parsed, reason = _parse_codes(market, codes)
    members_changed = set(parsed) != current
    if reason is not None:
        errors["codes"] = reason
    elif members_changed and _is_busy(request, market):
        # 이름만 고치는 것은 수집 중에도 받는다
        errors["busy"] = BUSY_MESSAGE
    symbols: list[Symbol] = []
    if not errors and members_changed:
        symbols, reason = _member_symbols(session, market, parsed)
        if reason is not None:
            errors["codes"] = reason
    edit = {"row": row, "name": name, "codes": codes[:GROUP_CODES_INPUT_LIMIT]}
    if errors:
        return _sectors_page(request, session, chosen, edit=edit, edit_errors=errors)

    try:
        if renamed:
            group.name = name
        if members_changed:
            session.add_all(symbols)
            session.flush()  # 새 종목의 id를 받는다
            session.execute(
                delete(SectorMember).where(
                    SectorMember.group_id == group.id,
                    SectorMember.symbol_id.notin_([symbol.id for symbol in symbols]),
                )
            )
            session.add_all(
                SectorMember(group_id=group.id, symbol_id=symbol.id)
                for symbol in symbols
                if symbol.code not in current
            )
            if is_custom:
                # 사용자 정의 그룹의 값은 구성 종목의 평균이라 지난 값이 모두 달라진다. 값이 없는
                # 그룹은 다음 수집이 처음부터 계산한다. 대표 ETF 그룹의 값은 ETF 일봉에서 나와
                # 그대로 둔다
                session.execute(delete(SectorDaily).where(SectorDaily.group_id == group.id))
                session.execute(delete(SectorReturn).where(SectorReturn.group_id == group.id))
        session.commit()
    except IntegrityError as exc:
        # 확인한 뒤 저장하기 전에 다른 곳(수집)이 같은 종목이나 같은 이름의 그룹을 만든 경우다
        session.rollback()
        logger.warning("섹터 그룹 %s 저장 실패: %s", group_id, exc.orig)
        errors = {"retry": RETRY_MESSAGE}
        return _sectors_page(request, session, chosen, edit=edit, edit_errors=errors)
    if members_changed:
        saved = MEMBERS_SAVED_NOTE if is_custom else CANDIDATES_SAVED_NOTE
        notice = f"저장했습니다: {group.name} {len(symbols)}종목 · {saved}"
    elif renamed:
        notice = f"저장했습니다: {group.name}"
    else:
        notice = f"바뀐 것이 없습니다: {group.name}"
    return _sectors_redirect(chosen, notice)


@router.post("/sectors/{group_id}/toggle", dependencies=[OriginCheck])
def toggle_sector_group(
    group_id: GroupId,
    session: SessionDep,
    q: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "",
    state: Annotated[str, Form()] = "",
) -> RedirectResponse:
    group = session.get(SectorGroup, group_id)
    if group is None:
        raise HTTPException(404, f"없는 섹터 그룹입니다: {group_id}")
    chosen = _sector_filter(group.market, q, kind, state)  # 모르는 종류는 바꾸기 전에 400이다
    # 꺼도 수집은 계속하고, 지난 판정은 그대로 둔다
    group.is_active = not group.is_active
    session.commit()
    action = "켰습니다" if group.is_active else "껐습니다"
    return _sectors_redirect(chosen, f"{action}: {group.name} · {NEXT_JUDGE_NOTE}")


# --- 기준 ---


def _setting_texts(session: Session) -> dict[str, str]:
    """지금 저장된 값을 기준 칸에 채울 글자로 바꾼 것. 체크박스는 켜져 있으면 `1`이다."""
    macro = settings.get(session, MACRO_KEY)
    texts = {}
    for name in SETTING_LABELS:
        if name in MACRO_FIELDS:
            texts[name] = ", ".join(macro.get(MACRO_FIELDS[name], []))
            continue
        value = settings.get(session, name)
        texts[name] = ("1" if value else "") if isinstance(value, bool) else f"{value:g}"
    return texts


def _parse_settings(
    session: Session, texts: dict[str, str]
) -> tuple[dict[str, Any], dict[str, str]]:
    """기준 칸의 글자를 설정값(키 → 값)으로 바꾼 것과, 틀린 칸의 이유(폼 항목 이름 → 이유).

    `texts`에 없는 거시지표 칸은 저장된 목록을 그대로 둔다.
    """
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    known = {series.code for series in queries.macro_series(session, active_only=False)}
    macro = settings.get(session, MACRO_KEY)
    for name, text in texts.items():
        if len(text) > SETTING_TEXT_LIMIT:
            errors[name] = f"{SETTING_TEXT_LIMIT}자까지입니다"
        elif name in MACRO_FIELDS:
            codes = [code.strip().upper() for code in text.split(",") if code.strip()]
            reason = settings.value_error(MACRO_KEY, codes)
            unknown = [code for code in codes if code not in known]
            if reason is None and unknown:
                reason = f"없는 지표 코드입니다: {', '.join(unknown)}"
            if reason is not None:
                errors[name] = reason
            macro[MACRO_FIELDS[name]] = codes
        else:
            kind = settings.EDITABLE[name].kind
            if kind is bool:
                values[name] = bool(text)  # 체크박스는 켰을 때만 값이 온다
            elif kind is int:
                # 소수(`5.5`)와 부호, 지수 표기는 정수로 읽지 않는다
                values[name] = int(text) if SETTING_INT_PATTERN.fullmatch(text) else None
            else:
                values[name] = float(text) if SETTING_DECIMAL_PATTERN.fullmatch(text) else None
            if reason := settings.value_error(name, values[name]):
                errors[name] = reason
    values[MACRO_KEY] = macro
    for low, high in ORDERED_SETTINGS:
        if low not in errors and high not in errors and values[low] > values[high]:
            errors[high] = f"{SETTING_LABELS[low]}({values[low]})보다 작을 수 없습니다"
    return values, errors


def _settings_page(
    request: Request,
    session: Session,
    now: dt.datetime,
    notice: str | None = None,
    texts: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
    rejudge: dict[str, str] | None = None,
    rejudge_errors: dict[str, str] | None = None,
) -> HTMLResponse:
    """기준 화면. `texts`는 기준 칸에, `rejudge`는 재계산 칸에 다시 채울 값이다."""
    rules = settings.EDITABLE
    context = {
        "active": "admin",
        "tab": "settings",
        "sections": SETTING_SECTIONS,
        "texts": texts or _setting_texts(session),
        "errors": errors or {},
        "labels": SETTING_LABELS,
        "macro_fields": MACRO_FIELDS,
        "flags": [name for name in SETTING_LABELS if name in rules and rules[name].kind is bool],
        "ranges": {
            name: f"{rules[name].low:g}~{rules[name].high:g}"
            for name in SETTING_LABELS
            if name in rules and rules[name].kind in (int, float)
        },
        "macro_max": f"{rules[MACRO_KEY].high:g}",
        "series": queries.macro_series(session, active_only=False),
        "periods": settings.get(session, "leading.periods"),
        "markets": MARKET_LABELS,
        "today": _today(now).isoformat(),
        "rejudge": rejudge or {},
        "rejudge_errors": rejudge_errors or {},
        "notice": notice,
    }
    failed = bool(errors or rejudge_errors)
    return render(request, session, "admin/settings.html", context, 400 if failed else 200)


@router.get("/settings")
def settings_page(
    request: Request,
    session: SessionDep,
    now: Annotated[dt.datetime, Depends(current_time)],
    notice: str | None = None,
) -> HTMLResponse:
    return _settings_page(request, session, now, notice=notice)


@router.post("/settings", dependencies=[OriginCheck], response_model=None)
def save_settings(
    request: Request,
    session: SessionDep,
    now: Annotated[dt.datetime, Depends(current_time)],
    form: Annotated[SettingsForm, Form()],
) -> HTMLResponse | RedirectResponse:
    """기준을 저장한다. 한 칸이라도 틀리면 아무것도 저장하지 않고, 바뀐 키만 저장한다."""
    # 요청에 없는 거시지표 칸(`None`)은 풀지 않아 저장된 목록이 그대로 남는다
    texts = {
        name: (value[-1] if isinstance(value, list) else value).strip()
        for name, value in form.model_dump(by_alias=True).items()
        if value is not None
    }
    values, errors = _parse_settings(session, texts)
    if errors:
        shown = {name: text[:SETTING_TEXT_LIMIT] for name, text in texts.items()}
        shown = {**_setting_texts(session), **shown}
        return _settings_page(request, session, now, texts=shown, errors=errors)
    changed = [key for key, value in values.items() if value != settings.get(session, key)]
    for key in changed:
        settings.put(session, key, values[key])
    session.commit()
    if not changed:
        return _redirect("/admin/settings", "바뀐 것이 없습니다")
    notice = f"저장했습니다: {len(changed)}개 항목 · 판정 기준은 다음 판정부터 쓰입니다"
    return _redirect("/admin/settings", notice)


@router.post("/settings/rejudge", dependencies=[OriginCheck], response_model=None)
def request_rejudge(
    request: Request,
    session: SessionDep,
    now: Annotated[dt.datetime, Depends(current_time)],
    market: Annotated[str, Form()] = "",
    start: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    """그 시장의 주도 섹터를 시작일부터(비우면 처음부터) 다시 판정하도록 요청한다."""
    start = start.strip()
    errors: dict[str, str] = {}
    first = None
    if market not in MARKET_LABELS:
        errors["market"] = "시장을 고르세요"
    if start:
        first = parse_date(start)
        if first is None:
            errors["start"] = f"{_date_error(start)}: {start[:REJUDGE_START_LIMIT]}"
        elif first > _today(now):
            errors["start"] = f"오늘보다 뒤의 날짜입니다: {format_date(first)}"
    if not errors and _is_busy(request, Market(market)):
        errors["busy"] = BUSY_MESSAGE
    if errors:
        entered = {"market": market, "start": start[:REJUDGE_START_LIMIT]}
        return _settings_page(request, session, now, rejudge=entered, rejudge_errors=errors)
    selected = Market(market)
    # 결과는 수집 이력에 남는다. 메시지는 보내지 않는다
    request.app.state.scheduler.run_now(REJUDGE_JOBS[selected], start=first)
    since = f"{format_date(first)}부터" if first else "처음부터"
    notice = f"다시 계산을 요청했습니다: {MARKET_LABELS[selected]} {since}"
    return _redirect("/admin/settings", f"{notice} · 결과는 수집 상태에서 봅니다")


# --- 이벤트 ---


def _today(now: dt.datetime) -> dt.date:
    """이벤트 목록의 "오늘". 한국 날짜다."""
    return now.astimezone(KST).date()


def _event_period(value: str) -> str:
    """목록의 기간. 모르는 값은 기본(앞으로 90일)으로 본다."""
    return value if value in EVENT_PERIODS else PERIOD_UPCOMING


def _event_range(period: str, today: dt.date) -> tuple[dt.date, dt.date]:
    """그 기간의 목록에 보이는 첫 날과 마지막 날."""
    if period == PERIOD_ALL:
        return dt.date.min, dt.date.max
    if period == PERIOD_YEAR:
        return today, today + dt.timedelta(days=EVENT_YEAR_DAYS)
    start = today - dt.timedelta(days=EVENT_PAST_DAYS) if period == PERIOD_PAST else today
    return start, today + dt.timedelta(days=HORIZON_DAYS)


def _events_redirect(
    notice: str, period: str, today: dt.date, dates: Collection[dt.date]
) -> RedirectResponse:
    """이벤트 화면으로 돌아간다. 고른 기간은 그대로 둔다.

    방금 다룬 이벤트의 날짜(`dates`)가 그 기간 밖이면 목록에 보이지 않으므로, 기간을 "전체"로
    바꾸고 알림에 적는다.
    """
    period = _event_period(period)
    start, end = _event_range(period, today)
    if any(not start <= date <= end for date in dates):
        period = PERIOD_ALL
        notice += " · 고른 기간 밖의 날짜가 있어 전체 기간으로 보여 줍니다"
    query = {"notice": notice, **({} if period == PERIOD_UPCOMING else {"period": period})}
    return RedirectResponse(f"/admin/events?{urlencode(query)}", status_code=303)


def _events_page(
    request: Request,
    session: Session,
    today: dt.date,
    period: str,
    notice: str | None = None,
    form: dict[str, Any] | None = None,
    errors: dict[str, str] | None = None,
    edit: dict[str, Any] | None = None,
    edit_errors: dict[str, str] | None = None,
) -> HTMLResponse:
    """이벤트 화면. `form`은 등록 칸에, `edit`는 고치기 칸에 다시 채울 값이다."""
    period = _event_period(period)
    series = queries.macro_series(session, active_only=False)
    context = {
        "active": "admin",
        "tab": "events",
        # 꺼진 것과 실적 발표도 함께 보여 준다
        "events": queries.events_between(session, *_event_range(period, today), shown_only=False),
        "series": series,
        "series_names": {item.code: item.name for item in series},
        "period": period,
        "periods": EVENT_PERIODS,
        "default_period": PERIOD_UPCOMING,
        "regions": REGION_LABELS,
        "categories": CATEGORY_LABELS,
        "manual_categories": MANUAL_CATEGORIES,
        "importances": IMPORTANCE_LABELS,
        "sources": SOURCE_LABELS,
        "manual": MANUAL_SOURCE,
        "earnings": EARNINGS_SOURCE,
        "high": Importance.HIGH,
        "notice": notice,
        "form": form or {"related": []},
        "errors": errors or {},
        "edit": edit,
        "edit_errors": edit_errors or {},
    }
    failed = bool(errors or edit_errors)
    return render(request, session, "admin/events.html", context, 400 if failed else 200)


def _date_error(text: str) -> str:
    """읽지 못한 날짜의 이유. 꼴은 맞지만 달력에 없는 날짜(`2027-02-30`)를 따로 알린다."""
    if DATE_PATTERN.fullmatch(text):
        return "없는 날짜입니다"
    return "2027-01-27처럼 적어야 합니다"


def _parse_event_dates(text: str) -> tuple[list[dt.date], dict[str, list[str]]]:
    """줄바꿈이나 쉼표로 나눈 날짜들과, 읽지 못한 것을 이유별로 모은 것(`3번째 2027-13-01`)."""
    dates: list[dt.date] = []
    wrong: dict[str, list[str]] = {}
    pieces = [piece.strip() for piece in re.split(r"[,\n]", text)]
    for number, piece in enumerate([piece for piece in pieces if piece], start=1):
        parsed = parse_date(piece)
        if parsed is None:
            wrong.setdefault(_date_error(piece), []).append(f"{number}번째 {piece}")
        else:
            dates.append(parsed)
    return dates, wrong


def _event_errors(
    session: Session, title: str, importance: str, note: str, related: list[str]
) -> dict[str, str]:
    """등록과 고치기가 함께 받는 칸(제목, 중요도, 메모, 관련 지표)의 틀린 곳과 이유."""
    errors: dict[str, str] = {}
    if not 1 <= len(title) <= EVENT_TITLE_MAX_LENGTH:
        errors["title"] = f"제목은 1~{EVENT_TITLE_MAX_LENGTH}자입니다"
    if importance not in IMPORTANCE_LABELS:
        errors["importance"] = "중요도를 고르세요"
    if len(note) > EVENT_NOTE_MAX_LENGTH:
        errors["note"] = f"메모는 {EVENT_NOTE_MAX_LENGTH}자까지입니다"
    known = {series.code for series in queries.macro_series(session, active_only=False)}
    unknown = [code for code in related if code not in known]
    if unknown:
        errors["related"] = f"없는 지표 코드입니다: {', '.join(unknown)}"
    return errors


def _manual_dates(session: Session, title: str, dates: list[dt.date]) -> dict[dt.date, bool]:
    """그 제목의 직접 등록 이벤트가 이미 있는 날짜와 켜져 있는지. 꺼진 것도 센다."""
    rows = session.execute(
        select(Event.date, Event.is_active).where(
            Event.source == MANUAL_SOURCE, Event.title == title, Event.date.in_(dates)
        )
    )
    return {date: is_active for date, is_active in rows}


@router.get("/events")
def events(
    request: Request,
    session: SessionDep,
    now: Annotated[dt.datetime, Depends(current_time)],
    period: str = PERIOD_UPCOMING,
    edit: int | None = None,
    notice: str | None = None,
) -> HTMLResponse:
    values = None
    if edit is not None:
        event = session.get(Event, edit)
        if event is None:
            raise HTTPException(404, f"없는 이벤트입니다: {edit}")
        values = {
            "event": event,
            "title": event.title,
            "importance": event.importance,
            "note": event.note or "",
            "related": event.related or [],
            "date": event.date.isoformat(),
        }
    return _events_page(request, session, _today(now), period, notice=notice, edit=values)


@router.post("/events", dependencies=[OriginCheck], response_model=None)
def register_events(
    request: Request,
    session: SessionDep,
    now: Annotated[dt.datetime, Depends(current_time)],
    title: Annotated[str, Form()] = "",
    region: Annotated[str, Form()] = "",
    category: Annotated[str, Form()] = "",
    importance: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
    dates: Annotated[str, Form()] = "",
    related: Annotated[list[str] | None, Form()] = None,
    period: Annotated[str, Form()] = PERIOD_UPCOMING,
) -> HTMLResponse | RedirectResponse:
    """같은 이벤트의 날짜 여러 개를 한 번에 직접 등록한다.

    틀린 칸이 하나라도 있으면 아무것도 저장하지 않는다. 같은 제목·같은 날짜의 직접 등록이 이미
    있는 날짜는 건너뛴다. 같은 날짜·같은 제목의 켜진 자동 이벤트는 그 자리에서 끈다.
    """
    title, note, related = title.strip(), note.strip(), related or []
    errors = _event_errors(session, title, importance, note, related)
    if region not in REGION_LABELS:
        errors["region"] = "지역을 고르세요"
    if category not in MANUAL_CATEGORIES:
        errors["category"] = "분류를 고르세요"
    parsed, wrong = _parse_event_dates(dates)
    if wrong:
        errors["dates"] = " · ".join(
            f"{reason}: {', '.join(pieces)}" for reason, pieces in wrong.items()
        )
    elif not parsed:
        errors["dates"] = "날짜를 하나 이상 넣으세요"
    if errors:
        form = {
            "title": title,
            "region": region,
            "category": category,
            "importance": importance,
            "note": note,
            "dates": dates,
            "related": related,
        }
        return _events_page(request, session, _today(now), period, form=form, errors=errors)

    existing = _manual_dates(session, title, parsed)
    # 입력 안에서 두 번 적은 날짜도 한 번만 넣는다
    new_dates = sorted(set(parsed) - set(existing))
    for date in new_dates:
        session.add(
            Event(
                source=MANUAL_SOURCE,
                # 직접 등록은 출처가 주는 번호가 없어 여기서 만든다. 무작위 값이며 날짜를 넣지
                # 않는다(뒤에 날짜를 고치면 `source_id`의 날짜와 어긋나 헷갈린다)
                source_id=uuid.uuid4().hex,
                date=date,
                region=region,
                category=category,
                importance=importance,
                title=title,
                related=related or None,
                note=note or None,
            )
        )
    # 다음 수집을 기다리지 않고, 같은 날짜·같은 제목의 자동 이벤트를 바로 끈다
    overlapped = disable_overlapped(session, title, new_dates)
    session.commit()
    notice = f"등록했습니다: {title} {len(new_dates)}건"
    if not new_dates:
        notice = f"등록한 것이 없습니다: {title}"
    skipped = []
    if repeated := len(parsed) - len(set(parsed)):
        skipped.append(f"입력에 중복된 날짜 {repeated}건")
    if existing:
        skipped.append(f"이미 있는 날짜 {len(existing)}건")
    if skipped:
        notice += f" · {', '.join(skipped)}은 건너뛰었습니다"
    if not all(existing.values()):
        notice += " · 꺼져 있는 이벤트와 겹칩니다"
    if overlapped:
        notice += f" · 같은 날짜의 자동 이벤트 {overlapped}건을 껐습니다"
    return _events_redirect(notice, period, _today(now), parsed)


@router.post("/events/{event_id}", dependencies=[OriginCheck], response_model=None)
def save_event(
    event_id: int,
    request: Request,
    session: SessionDep,
    now: Annotated[dt.datetime, Depends(current_time)],
    title: Annotated[str, Form()] = "",
    importance: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
    date: Annotated[str, Form()] = "",
    related: Annotated[list[str] | None, Form()] = None,
    period: Annotated[str, Form()] = PERIOD_UPCOMING,
) -> HTMLResponse | RedirectResponse:
    """이벤트의 제목, 중요도, 메모, 관련 지표를 고친다. 날짜는 직접 등록한 것만 고친다."""
    event = session.get(Event, event_id)
    if event is None:
        raise HTTPException(404, f"없는 이벤트입니다: {event_id}")
    title, note, date, related = title.strip(), note.strip(), date.strip(), related or []
    errors = _event_errors(session, title, importance, note, related)
    new_date = event.date
    if event.source != MANUAL_SOURCE:
        # 자동 이벤트의 날짜는 출처가 정한다. 화면에 칸이 없으므로 다른 날짜가 오면 막는다
        if date and date != event.date.isoformat():
            errors["date"] = "자동으로 받은 이벤트의 날짜는 고칠 수 없습니다"
    else:
        parsed = parse_date(date)
        if parsed is None:
            errors["date"] = f"{_date_error(date)}: {date or '(빈 값)'}"
        else:
            new_date = parsed
            changed = (title, new_date) != (event.title, event.date)
            if changed and "title" not in errors and _manual_dates(session, title, [new_date]):
                errors["date"] = "같은 제목·같은 날짜의 직접 등록 이벤트가 이미 있습니다"
    if errors:
        values = {
            "event": event,
            "title": title,
            "importance": importance,
            "note": note,
            "related": related,
            "date": date,
        }
        return _events_page(request, session, _today(now), period, edit=values, edit_errors=errors)
    event.title, event.importance, event.date = title, importance, new_date
    event.note, event.related = note or None, related or None
    session.commit()
    notice = f"고쳤습니다: {event.title} ({format_date(event.date)})"
    return _events_redirect(notice, period, _today(now), [event.date])


@router.post("/events/{event_id}/toggle", dependencies=[OriginCheck])
def toggle_event(
    event_id: int,
    session: SessionDep,
    now: Annotated[dt.datetime, Depends(current_time)],
    period: Annotated[str, Form()] = PERIOD_UPCOMING,
) -> RedirectResponse:
    event = session.get(Event, event_id)
    if event is None:
        raise HTTPException(404, f"없는 이벤트입니다: {event_id}")
    # 사용자가 끈 것은 표시해 두어 수집이 다시 켜지 않게 하고, 켜면 표시를 지운다
    event.is_active = not event.is_active
    event.disabled_by_user = not event.is_active
    session.commit()
    action = "켰습니다" if event.is_active else "껐습니다"
    notice = f"{action}: {event.title} ({format_date(event.date)})"
    return _events_redirect(notice, period, _today(now), [event.date])


def _split_run_message(message: str | None) -> tuple[str, list[str]]:
    """수집 이력의 문구를 (작업의 원인, 덧붙인 알림 실패들)로 나눈다.

    작업 실행 틀은 원인 다음 줄부터 알림 실패 문구를 덧붙인다. 성공한 실행에는 덧붙임만 있다.
    알림 실패는 화면이 배지로 적으므로 머리말을 뗀다.
    """
    lines = (message or "").split("\n")
    prefix = alerts.FAILURE_PREFIX
    cause = "\n".join(line for line in lines if not line.startswith(prefix))
    return cause, [line.removeprefix(prefix) for line in lines if line.startswith(prefix)]


@router.get("/collect")
def collect(
    request: Request,
    session: SessionDep,
    failed: int = 0,
    job: str = "",
    notice: str | None = None,
) -> HTMLResponse:
    scheduler = request.app.state.scheduler
    # 이력을 한 작업으로 좁힌다. 없는 이름은 전체로 본다
    selected_job = job if job in scheduler.jobs else ""
    runs = queries.recent_runs(session, failed_only=bool(failed), job=selected_job or None)
    context = {
        "active": "admin",
        "tab": "collect",
        "jobs": scheduler.jobs.values(),
        "job_labels": {name: job.label for name, job in scheduler.jobs.items()},
        "running": scheduler.running_jobs(),
        "last_runs": queries.last_runs(session, scheduler.jobs),
        "runs": runs,
        "run_messages": {run.id: _split_run_message(run.error_message) for run in runs},
        "failed_only": bool(failed),
        "selected_job": selected_job,
        "badges": STATUS_BADGES,
        "adapters": [(adapter.name, adapter.available()) for adapter in routing.adapters()],
        "notice": notice,
    }
    return render(request, session, "admin/collect.html", context)


@router.post("/collect/{job}/run", dependencies=[OriginCheck])
def run_job_now(job: str, request: Request) -> RedirectResponse:
    scheduler = request.app.state.scheduler
    if job not in scheduler.jobs:
        raise HTTPException(404, f"없는 작업입니다: {job}")
    label = scheduler.jobs[job].label
    if scheduler.jobs[job].schedule is None:
        # 일정 없는 작업(주도 섹터 재계산)은 인자를 받는 화면에서만 요청한다
        raise HTTPException(400, f"수집 상태 화면에서 실행하지 않는 작업입니다: {label}")
    running = job in scheduler.running_jobs()
    scheduler.run_now(job)
    if running:
        return _redirect("/admin/collect", f"실행 중입니다. 끝난 뒤 다시 실행합니다: {label}")
    return _redirect("/admin/collect", f"실행을 요청했습니다: {label}")


@router.post("/collect/adapters/{name}/check", dependencies=[OriginCheck])
def check_adapter(name: str) -> RedirectResponse:
    adapter = routing.get(name)
    if adapter is None:
        raise HTTPException(404, f"없는 어댑터입니다: {name}")
    if not adapter.available():
        return _redirect("/admin/collect", f"미설정이라 점검하지 않았습니다: {name}")
    try:
        adapter.check()
    except AdapterError as exc:
        return _redirect("/admin/collect", f"점검 실패: {name} · {exc.kind} · {exc.cause}")
    return _redirect("/admin/collect", f"점검 성공: {name}")


# --- 알림 ---


def _channel_states(config: Config) -> list[ChannelState]:
    """채널별 설정 상태. 어댑터 등록 여부가 아니라 환경변수로 본다(어댑터와 같은 기준이다)."""
    states = []
    for name, label, fields in ALERT_CHANNELS:
        variables = [(field.upper(), bool(getattr(config, field))) for field in fields]
        problems = [f"{variable} 없음" for variable, is_set in variables if not is_set]
        url = config.discord_webhook_url
        # 주소 모양이 틀리면 어댑터가 미설정으로 본다. 주소는 적지 않는다
        if name == "discord" and url and webhook_token(url) is None:
            problems.append("DISCORD_WEBHOOK_URL이 웹훅 주소 모양이 아님")
        states.append(ChannelState(name, label, variables, problems))
    return states


def _trial_notice(results: list[alerts.TrialResult]) -> str:
    """시험 발송의 결과 한 줄. 원인 문구는 길이를 제한한다."""
    if not results:
        return "설정된 채널이 없어 시험 발송을 보내지 않았습니다"
    parts = []
    for result in results:
        if result.ok:
            parts.append(f"{result.channel} 성공")
            continue
        cause = " ".join((result.cause or "원인 없음").split())
        if len(cause) > TRIAL_CAUSE_MAX_LENGTH:
            cause = cause[:TRIAL_CAUSE_MAX_LENGTH] + "…"
        parts.append(f"{result.channel} 실패({result.error_kind}: {cause})")
    return f"시험 발송: {' · '.join(parts)}"


@router.get("/alerts")
def alerts_page(request: Request, session: SessionDep, notice: str | None = None) -> HTMLResponse:
    channels = _channel_states(request.app.state.config)
    context = {
        "active": "admin",
        "tab": "alerts",
        "channels": channels,
        "any_ready": any(channel.ready for channel in channels),
        "logs": queries.recent_alerts(session),
        "log_limit": queries.ALERT_LOG_LIMIT,
        "kinds": ALERT_KIND_LABELS,
        "notice": notice,
    }
    return render(request, session, "admin/alerts.html", context)


@router.post("/alerts/trial", dependencies=[OriginCheck])
def send_trial_alert(
    session: SessionDep, now: Annotated[dt.datetime, Depends(current_time)]
) -> RedirectResponse:
    """설정된 모든 채널에 시험 메시지를 그 자리에서 보낸다. 발송 기록은 남기지 않는다."""
    return _redirect("/admin/alerts", _trial_notice(alerts.send_trial(session, now)))
