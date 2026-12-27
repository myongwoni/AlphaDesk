"""관리 화면. 값을 바꾸는 요청은 POST로 받고 `Origin`을 확인한 뒤 303으로 돌아간다."""

import logging
import re
from typing import Annotated, cast
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from alpha_desk import queries, routing
from alpha_desk.collectors import IDENTIFIER_COLUMNS
from alpha_desk.domain import (
    AdapterError,
    Company,
    DataKind,
    LoadStatus,
    Market,
    RunStatus,
    SymbolKind,
)
from alpha_desk.models import Symbol
from alpha_desk.ports import CompanySource
from alpha_desk.web import get_session, render
from alpha_desk.web.pages import MARKET_LABELS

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
    if symbol is None:
        identifier = None
        if not name:
            # 이름을 비워 두면 종목 코드로 찾아 이름과 식별자를 채운다
            company = _find_company(session, selected, code)
            if company is None or not company.name.strip():
                errors = {"name": "종목 코드로 이름을 찾지 못했습니다. 이름을 입력해 주세요"}
                return _watchlist_page(request, session, form=form, errors=errors)
            name = company.name.strip()[:NAME_MAX_LENGTH]
            # 식별자는 공시와 재무를 받는 주식에만 둔다. ETF는 찾은 이름만 쓴다
            if kind == SymbolKind.STOCK and company.identifier:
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
        symbol = Symbol(
            market=selected,
            code=code,
            name=name,
            kind=SymbolKind(kind),
            currency=CURRENCIES[selected],
            is_watch=True,
        )
        if identifier:
            setattr(symbol, IDENTIFIER_COLUMNS[selected], identifier)
        session.add(symbol)
    elif symbol.kind == SymbolKind.INDEX:
        errors = {"code": "지수는 관심종목으로 등록할 수 없습니다"}
        return _watchlist_page(request, session, form=form, errors=errors)
    elif symbol.is_watch:
        return _redirect("/admin/watchlist", f"이미 등록된 종목입니다: {symbol.name} ({code})")
    else:
        symbol.is_watch = True  # 이미 있는 종목은 관심 표시만 켠다. 종류는 바꾸지 않는다
    session.commit()
    notice = f"등록했습니다: {symbol.name} ({code})"
    # 과거 일봉을 바로 받는다. 주식이면 공시와 재무도 받는다.
    # 실행 중인 작업은 그 실행이 끝난 직후에 한 번 더 실행된다
    scheduler = request.app.state.scheduler
    scheduler.run_now(queries.COLLECT_JOBS[selected])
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
    context = {
        "active": "admin",
        "tab": "collect",
        "jobs": scheduler.jobs.values(),
        "job_labels": {name: job.label for name, job in scheduler.jobs.items()},
        "running": scheduler.running_jobs(),
        "last_runs": queries.last_runs(session, scheduler.jobs),
        "runs": queries.recent_runs(session, failed_only=bool(failed), job=selected_job or None),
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
