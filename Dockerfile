# syntax=docker/dockerfile:1

# --- 설치 단계: 잠금 파일대로 가상환경만 만든다 ---
FROM python:3.14-slim AS builder

# uv는 설치 단계에서만 쓴다(WSL과 같은 버전)
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /bin/uv

ENV UV_NO_CACHE=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

WORKDIR /app
COPY pyproject.toml uv.lock ./
# 프로젝트는 패키지로 설치하지 않는다(`alembic.ini`·`migrations/`를 패키지의 위 폴더에서 찾는다)
RUN uv sync --locked --no-dev --no-install-project


# --- 실행 단계 ---
FROM python:3.14-slim

# 가상환경의 파이썬을 바로 쓴다(`uv run`을 거치면 종료 신호가 늦게 닿는다)
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Seoul

# 호스트의 `data/` 소유자와 맞추려고 uid·gid를 1000으로 고정한다
RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --create-home app

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY alpha_desk/ /app/alpha_desk/
COPY migrations/ /app/migrations/
COPY alembic.ini /app/alembic.ini

# 쓰는 곳은 이 둘뿐이다: DB·백업·기업 목록 캐시(`data`), yfinance 캐시(`.tmp`)
RUN mkdir -p /app/data /app/.tmp \
    && chown app:app /app/data /app/.tmp

USER app
EXPOSE 8000

# 이미지에 curl이 없어 파이썬으로 확인한다. 200이 아니면 예외나 종료 코드 1로 실패한다
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=5).status == 200 else 1)"]

CMD ["python", "-m", "alpha_desk", "serve"]
