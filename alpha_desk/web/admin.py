"""관리 화면. 값을 바꾸는 요청은 POST로 받고 `Origin`을 확인한 뒤 303으로 돌아간다."""

import re
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from alpha_desk import queries
from alpha_desk.domain import Market, RunStatus, SymbolKind
from alpha_desk.models import Symbol
from alpha_desk.web import get_session, render
from alpha_desk.web.pages import MARKET_LABELS

CODE_PATTERNS = {
    Market.KR: (re.compile(r"[0-9A-Z]{6}"), "국장 코드는 영숫자 6자리입니다"),
    Market.US: (re.compile(r"[0-9A-Z.\-]{1,10}"), "미장 코드는 영문·숫자·.·-로 1~10자입니다"),
}
CURRENCIES = {Market.KR: "KRW", Market.US: "USD"}
NAME_MAX_LENGTH = 50
# 결과 표시: (문구, 배지 종류)
STATUS_BADGES = {
    RunStatus.RUNNING: ("실행 중", "warn"),
    RunStatus.SUCCESS: ("성공", "ok"),
    RunStatus.FAILED: ("실패", "fail"),
    RunStatus.SKIPPED: ("건너뜀", ""),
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
    context = {
        "active": "admin",
        "tab": "watchlist",
        "markets": MARKET_LABELS,
        "symbols": symbols,
        "counts": {
            market: sum(symbol.market == market for symbol in symbols) for market in MARKET_LABELS
        },
        "notice": notice,
        "form": form or {},
        "errors": errors or {},
    }
    return render(request, session, "admin/watchlist.html", context, 400 if errors else 200)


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
) -> HTMLResponse | RedirectResponse:
    code, name = code.strip().upper(), name.strip()
    errors: dict[str, str] = {}
    if market not in MARKET_LABELS:
        errors["market"] = "시장을 고르세요"
    else:
        pattern, reason = CODE_PATTERNS[Market(market)]
        if not pattern.fullmatch(code):
            errors["code"] = reason
    if not 1 <= len(name) <= NAME_MAX_LENGTH:
        errors["name"] = f"이름은 1~{NAME_MAX_LENGTH}자입니다"
    if errors:
        form = {"market": market, "code": code, "name": name}
        return _watchlist_page(request, session, form=form, errors=errors)

    selected = Market(market)
    symbol = session.scalar(select(Symbol).where(Symbol.market == selected, Symbol.code == code))
    if symbol is None:
        symbol = Symbol(
            market=selected,
            code=code,
            name=name,
            kind=SymbolKind.STOCK,
            currency=CURRENCIES[selected],
            is_watch=True,
        )
        session.add(symbol)
    elif symbol.is_watch:
        return _redirect("/admin/watchlist", f"이미 등록된 종목입니다: {symbol.name} ({code})")
    else:
        symbol.is_watch = True  # 이미 있는 종목은 관심 표시만 켠다
    session.commit()
    return _redirect("/admin/watchlist", f"등록했습니다: {symbol.name} ({code})")


@router.post("/watchlist/{symbol_id}/toggle", dependencies=[OriginCheck])
def toggle_symbol(symbol_id: int, session: SessionDep) -> RedirectResponse:
    symbol = session.get(Symbol, symbol_id)
    if symbol is None or not symbol.is_watch:
        raise HTTPException(404, f"관심종목이 아닙니다: {symbol_id}")
    symbol.is_active = not symbol.is_active
    session.commit()
    action = "켰습니다" if symbol.is_active else "껐습니다"
    return _redirect("/admin/watchlist", f"{action}: {symbol.name} ({symbol.code})")


@router.get("/collect")
def collect(
    request: Request, session: SessionDep, failed: int = 0, notice: str | None = None
) -> HTMLResponse:
    scheduler = request.app.state.scheduler
    context = {
        "active": "admin",
        "tab": "collect",
        "jobs": scheduler.jobs.values(),
        "job_labels": {name: job.label for name, job in scheduler.jobs.items()},
        "running": scheduler.running_jobs(),
        "last_runs": queries.last_runs(session, scheduler.jobs),
        "runs": queries.recent_runs(session, failed_only=bool(failed)),
        "failed_only": bool(failed),
        "badges": STATUS_BADGES,
        "notice": notice,
    }
    return render(request, session, "admin/collect.html", context)


@router.post("/collect/{job}/run", dependencies=[OriginCheck])
def run_job_now(job: str, request: Request) -> RedirectResponse:
    scheduler = request.app.state.scheduler
    if job not in scheduler.jobs:
        raise HTTPException(404, f"없는 작업입니다: {job}")
    label = scheduler.jobs[job].label
    if job in scheduler.running_jobs():
        return _redirect("/admin/collect", f"이미 실행 중입니다: {label}")
    scheduler.run_now(job)
    return _redirect("/admin/collect", f"실행을 요청했습니다: {label}")
