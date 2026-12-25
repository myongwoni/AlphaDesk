"""웹 화면. 라우트가 함께 쓰는 세션과 화면 그리기를 둔다."""

import datetime as dt
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from alpha_desk import __version__, queries
from alpha_desk.models import CollectRun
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


TEMPLATES.env.filters["kst"] = format_kst
TEMPLATES.env.filters["duration"] = format_duration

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
