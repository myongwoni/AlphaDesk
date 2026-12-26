"""실행 명령: `uv run python -m alpha_desk <명령>`."""

import argparse
import datetime as dt
import logging
import sys
from collections.abc import Sequence
from typing import cast

import uvicorn

from alpha_desk import queries, routing
from alpha_desk.adapters.kiwoom import US_EXCHANGES
from alpha_desk.config import Config, ConfigError, load_config
from alpha_desk.db import create_db_engine, create_session_factory, migrate
from alpha_desk.domain import AdapterError, DailyBar, Market, RunStatus, SymbolKind
from alpha_desk.ports import DailyBarSource
from alpha_desk.scheduler import JOBS, KST, JobContext, Scheduler
from alpha_desk.web.app import create_app

COMPARE_TOP = 5  # 차이가 큰 날짜를 몇 개 보여 줄지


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


def _fetch_us_bars(
    name: str, codes: Sequence[str], start: dt.date, end: dt.date
) -> tuple[str, list[DailyBar]] | str:
    """등록된 어댑터로 `codes`를 차례로 받아 일봉이 있는 첫 코드와 일봉을 돌려준다.

    받지 못하면 원인을 적은 문장을 돌려준다.
    """
    adapter = routing.get(name)
    if adapter is None:
        return f"{name}: 등록되지 않은 어댑터입니다"
    if not adapter.available():
        return f"{name}: 미설정입니다(키가 없습니다)"
    source = cast(DailyBarSource, adapter)
    try:
        for code in codes:
            bars = source.daily_bars(Market.US, SymbolKind.STOCK, code, start, end)
            if bars:
                return code, bars
    except AdapterError as exc:
        return f"{name}: 조회 실패({exc.kind}) {exc}"
    return f"{name}: {', '.join(codes)}의 일봉이 없습니다({start} ~ {end})"


def _compare(config: Config, ticker: str, days: int, today: dt.date) -> int:
    """미국 종목 하나의 종가를 kiwoom과 yahoo로 받아 비교한다. DB는 쓰지 않는다."""
    routing.register_adapters(config)
    # 거래일 `days`개가 들어올 만큼 넉넉히 앞에서부터 받는다
    start = today - dt.timedelta(days=int(days * 1.5) + 10)
    # 키움은 거래소를 알아야 한다. 조회되는 첫 거래소를 쓴다
    kiwoom_codes = [f"{exchange}:{ticker}" for exchange in US_EXCHANGES]
    kiwoom = _fetch_us_bars("kiwoom", kiwoom_codes, start, today)
    yahoo = _fetch_us_bars("yahoo", [ticker], start, today)
    failures = [found for found in (kiwoom, yahoo) if isinstance(found, str)]
    if isinstance(kiwoom, str) or isinstance(yahoo, str):
        for failure in failures:
            print(failure, file=sys.stderr)
        return 1

    kiwoom_code, kiwoom_bars = kiwoom
    yahoo_code, yahoo_bars = yahoo
    yahoo_closes = {bar.date: bar.close for bar in yahoo_bars}
    # (날짜, kiwoom 종가, yahoo 종가). 공통 날짜 가운데 최근 `days`개
    rows = [
        (bar.date, bar.close, yahoo_closes[bar.date])
        for bar in sorted(kiwoom_bars, key=lambda bar: bar.date)
        if bar.date in yahoo_closes
    ][-days:]
    if not rows:
        print(
            f"공통 날짜가 없습니다: kiwoom {kiwoom_code} {len(kiwoom_bars)}일, "
            f"yahoo {yahoo_code} {len(yahoo_bars)}일",
            file=sys.stderr,
        )
        return 1
    diffs = [(date, a, b, abs(a - b) / b * 100) for date, a, b in rows]
    worst = sorted(diffs, key=lambda diff: diff[3], reverse=True)[:COMPARE_TOP]

    print(f"{ticker} 종가 비교: kiwoom {kiwoom_code} / yahoo {yahoo_code}")
    print(f"비교 기간: {diffs[0][0]} ~ {diffs[-1][0]}")
    print(f"공통 날짜: {len(diffs)}일 (kiwoom {len(kiwoom_bars)}일, yahoo {len(yahoo_bars)}일)")
    print(f"최대 차이: {worst[0][3]:.4f}%")
    print(f"평균 차이: {sum(diff[3] for diff in diffs) / len(diffs):.4f}%")
    print(f"차이가 큰 날짜 {len(worst)}개")
    print(f"  {'날짜':<8}{'kiwoom':>12}{'yahoo':>12}  차이(%)")
    for date, a, b, pct in worst:
        print(f"  {date}{a:>12.4f}{b:>12.4f}{pct:>9.4f}")
    return 0


def main(
    argv: Sequence[str] | None = None,
    env_file: str | None = ".env",
    today: dt.date | None = None,
) -> int:
    """`today`는 `compare`가 쓰는 한국시간 오늘이다. 비우면 지금 날짜를 쓴다."""
    parser = argparse.ArgumentParser(
        prog="python -m alpha_desk", description="alpha-desk 실행 명령"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="서버 실행 (워커 1개)")
    run_parser = commands.add_parser("run", help="작업 하나를 바로 실행")
    run_parser.add_argument("job", choices=[job.name for job in JOBS], help="작업 이름")
    compare_parser = commands.add_parser(
        "compare", help="미국 종목의 종가를 kiwoom과 yahoo로 받아 비교 (DB에 저장하지 않음)"
    )
    compare_parser.add_argument("ticker", help="미국 종목 티커 (예: AAPL)")
    compare_parser.add_argument("--days", type=int, default=250, help="비교할 거래일 수")
    args = parser.parse_args(argv)
    if args.command == "compare" and args.days < 1:
        parser.error("--days는 1 이상이어야 합니다")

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
    if args.command == "compare":
        return _compare(
            config, args.ticker.upper(), args.days, today or dt.datetime.now(KST).date()
        )
    return _run(config, args.job)
