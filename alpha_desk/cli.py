"""실행 명령: `uv run python -m alpha_desk <명령>`."""

import argparse
import logging
import sys
from collections.abc import Sequence

import uvicorn

from alpha_desk import queries
from alpha_desk.config import Config, ConfigError, load_config
from alpha_desk.db import create_db_engine, create_session_factory, migrate
from alpha_desk.domain import RunStatus
from alpha_desk.scheduler import JOBS, JobContext, Scheduler
from alpha_desk.web.app import create_app


def _serve(config: Config) -> int:
    # 앱 객체를 직접 넘기면 워커는 1개다. 워커가 늘면 스케줄러도 늘어 작업이 중복 실행된다.
    uvicorn.run(create_app(config), host=config.web_host, port=config.web_port, log_config=None)
    return 0


def _run(config: Config, job: str) -> int:
    """작업 하나를 바로 실행한다. 성공이면 0, 아니면 1을 돌려준다."""
    migrate(config)
    engine = create_db_engine(config)
    try:
        session_factory = create_session_factory(engine)
        scheduler = Scheduler(JobContext(config=config, session_factory=session_factory))
        scheduler.run_job(job)
        with session_factory() as session:
            run = queries.last_runs(session, [job])[job]
        print(
            f"{job}: {run.status} ({run.row_count}건)"
            + (f" {run.error_message}" if run.error_message else "")
        )
        return 0 if run.status == RunStatus.SUCCESS else 1
    finally:
        engine.dispose()


def main(argv: Sequence[str] | None = None, env_file: str | None = ".env") -> int:
    parser = argparse.ArgumentParser(
        prog="python -m alpha_desk", description="alpha-desk 실행 명령"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="서버 실행 (워커 1개)")
    run_parser = commands.add_parser("run", help="작업 하나를 바로 실행")
    run_parser.add_argument("job", choices=[job.name for job in JOBS], help="작업 이름")
    args = parser.parse_args(argv)

    try:
        config = load_config(env_file)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 1
    logging.basicConfig(
        level=config.log_level,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if args.command == "serve":
        return _serve(config)
    return _run(config, args.job)
