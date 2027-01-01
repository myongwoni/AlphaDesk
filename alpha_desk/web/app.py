"""FastAPI 앱 구성. 시작 순서는 전체 구조 명세(DG03) 2절을 따른다."""

import datetime as dt
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Receive, Scope, Send

from alpha_desk import routing
from alpha_desk.config import Config
from alpha_desk.db import create_db_engine, create_session_factory, migrate
from alpha_desk.scheduler import JobContext, Scheduler, fail_stale_runs
from alpha_desk.seed import seed
from alpha_desk.web import WEB_DIR, admin, api, pages, render_error

logger = logging.getLogger(__name__)

ENCODED_SLASH = re.compile(rb"%2f|%5c", re.IGNORECASE)


class RejectEncodedSlash:
    """경로에 인코딩된 `/`나 `\\`가 있는 요청을 400으로 거절하는 ASGI 미들웨어."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # 서버가 경로를 풀어 라우팅하므로 `/admin%2Fcollect`가 `/admin/collect`로 처리된다.
        # 앞단(Cloudflare Access)의 경로 정책은 이를 `/admin` 아래로 보지 않을 수 있다
        if scope["type"] == "http" and ENCODED_SLASH.search(scope.get("raw_path") or b""):
            message = "주소의 경로에 인코딩된 구분자(%2F, %5C)를 쓸 수 없습니다"
            await render_error(Request(scope), 400, message)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_app(config: Config, run_scheduler: bool = True) -> FastAPI:
    """앱을 만든다. 테스트는 `run_scheduler=False`로 만든다."""
    # 2. DB 구조를 최신으로 올리고, 꺼지면서 남은 실행 중 이력을 정리한다
    migrate(config)
    engine = create_db_engine(config)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        fail_stale_runs(session, dt.datetime.now(dt.UTC))
        seed(session)  # 3. 초기 데이터
        session.commit()
    routing.register_adapters(config)  # 4. 어댑터 등록
    scheduler = Scheduler(JobContext(config=config, session_factory=session_factory))

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if run_scheduler:
            scheduler.start(dt.datetime.now(dt.UTC))  # 5~6. 작업 등록, 놓친 작업 실행
        try:
            yield
        finally:
            scheduler.shutdown()
            engine.dispose()

    # API 문서 경로(`/openapi.json`, `/docs`, `/redoc`)를 끈다. 관리 경로의 목록이 사이트 정책만
    # 통과한 사람에게 보이지 않게 한다
    app = FastAPI(title="alpha-desk", lifespan=lifespan, openapi_url=None)
    app.add_middleware(RejectEncodedSlash)
    app.state.config = config
    app.state.session_factory = session_factory
    app.state.scheduler = scheduler
    app.state.run_scheduler = run_scheduler

    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    app.include_router(pages.router)
    app.include_router(admin.router)
    app.include_router(api.router)

    @app.exception_handler(StarletteHTTPException)
    def http_error(request: Request, exc: StarletteHTTPException) -> HTMLResponse:
        message = str(exc.detail)
        if exc.status_code == 404 and message == HTTPStatus.NOT_FOUND.phrase:
            message = f"요청한 주소가 없습니다: {request.url.path}"
        return render_error(request, exc.status_code, message)

    @app.exception_handler(RequestValidationError)
    def invalid_request(request: Request, exc: RequestValidationError) -> HTMLResponse:
        fields = ", ".join(".".join(str(part) for part in error["loc"]) for error in exc.errors())
        return render_error(request, 400, f"요청 값이 올바르지 않습니다: {fields}")

    @app.exception_handler(Exception)
    def unexpected_error(request: Request, exc: Exception) -> HTMLResponse:
        logger.error("처리하지 못한 예외: %s %s", request.method, request.url.path, exc_info=exc)
        # 예외 본문에는 경로나 쿼리 같은 내부 정보가 들어갈 수 있어 화면에는 종류만 적는다
        message = f"{type(exc).__name__}: 자세한 내용은 서버 로그를 확인하세요"
        return render_error(request, 500, message)

    return app
