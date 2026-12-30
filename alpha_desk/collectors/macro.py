"""거시지표 수집. DB 명세(DG02) 3.4절·5절과 어댑터 명세(DG01) 5절을 따른다."""

import datetime as dt
import logging
import math
from typing import cast

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from alpha_desk import domain, models, routing, settings
from alpha_desk.collectors import (
    KST,
    JobContext,
    JobResult,
    format_changes_from,
    merge_results,
    years_before,
)
from alpha_desk.domain import AdapterError, ErrorKind, FormatChangedError, MacroFrequency
from alpha_desk.ports import MacroSource

logger = logging.getLogger(__name__)

OVERLAP_DAYS = 7  # 일별 지표는 마지막 저장일의 이만큼 앞에서부터 다시 받아 덮어쓴다
# 월간 지표는 날짜가 그달 1일이라 7일 앞에서는 지난달 하나만 다시 받는다. 발표 뒤 몇 달 동안
# 값이 수정되므로(미국 소비자물가) 마지막 저장 월의 이만큼 앞 달부터 다시 받는다
OVERLAP_MONTHS = 3


def collect(context: JobContext, now: dt.datetime) -> JobResult:
    """켜진 거시지표를 화면 순서대로 하나씩 받아 덮어쓴다.

    지표 하나 단위로 커밋한다. 한 지표가 실패해도 나머지는 계속한다. 건수는 넣거나 덮어쓴 행 수다.
    어댑터가 지표마다 정해져 있어 연결 설정(`route.*`) 없이 이름으로 찾고, 실패해도 다른
    어댑터로 넘어가지 않는다.
    같은 어댑터의 지표가 여럿이어도 호출 수를 세지 않는다. 시간당 10회뿐인 `goldapi`는 지표가
    하나(금 현물)이고 지표마다 한 번만 부르므로 한 실행에 한 번이다.
    """
    today = now.astimezone(KST).date()
    with context.session_factory() as session:
        years: int = settings.get(session, "backfill.years")
        series_ids = session.scalars(
            select(models.MacroSeries.id)
            .where(models.MacroSeries.is_active)
            .order_by(models.MacroSeries.sort_order, models.MacroSeries.id)
        ).all()
    results = []
    for series_id in series_ids:
        with context.session_factory() as session:
            results.append(_collect_series(session, series_id, today, years))
    return merge_results(*results)


def _collect_series(session: Session, series_id: int, today: dt.date, years: int) -> JobResult:
    """지표 하나를 받아 저장하고 커밋한다. 실패하면 실패 대상으로 돌려준다."""
    series = session.get_one(models.MacroSeries, series_id)
    adapter = routing.get(series.adapter)
    if adapter is None or not hasattr(adapter, "macro_points"):
        # 지표의 `adapter`가 잘못 적힌 경우다. 조용히 넘기면 값이 영영 쌓이지 않는다
        logger.warning(
            "거시지표 %s 실패: %s는 거시지표를 주는 어댑터가 아닙니다", series.code, series.adapter
        )
        return JobResult(failed_targets=(series.code,), error_kind=ErrorKind.NOT_SUPPORTED)
    if not adapter.available():
        # 키가 없는 어댑터는 미설정으로 두고 건너뛴다(코딩 규칙 5절). 실패로 치지 않는다
        logger.info("거시지표 %s 건너뜀: %s가 설정되지 않았습니다", series.code, adapter.name)
        return JobResult()
    last_date = session.scalar(
        select(func.max(models.MacroValue.date)).where(models.MacroValue.series_id == series.id)
    )
    start = years_before(today, years) if last_date is None else _overlap_start(series, last_date)
    try:
        points = cast(MacroSource, adapter).macro_points(series.source_code, start, today)
    except AdapterError as exc:
        logger.warning("거시지표 %s 실패: %s", series.code, exc)
        return JobResult(
            failed_targets=(series.code,),
            adapters=(adapter.name,),
            error_kind=exc.kind,
            raw_response=exc.raw_response if isinstance(exc, FormatChangedError) else None,
            format_changes=format_changes_from(exc),
        )
    row_count = _store(session, series.id, _valid_points(series.code, points, today))
    session.commit()
    return JobResult(row_count=row_count, adapters=(adapter.name,))


def _overlap_start(series: models.MacroSeries, last_date: dt.date) -> dt.date:
    """값이 있는 지표를 다시 받기 시작할 날짜."""
    if series.frequency != MacroFrequency.MONTHLY:
        return last_date - dt.timedelta(days=OVERLAP_DAYS)
    months = last_date.year * 12 + last_date.month - 1 - OVERLAP_MONTHS
    return dt.date(months // 12, months % 12 + 1, 1)


def _valid_points(
    code: str, points: list[domain.MacroPoint], today: dt.date
) -> list[domain.MacroPoint]:
    """저장할 수 있는 값만 남긴다. 버린 것이 있으면 로그에 남긴다.

    어댑터가 걸러 주지만 한 번 더 막는다. 유한수가 아닌 값(`NaN`, 무한대)은 화면의 계산과 JSON을
    깨뜨리고, 오늘(한국 날짜)보다 뒤의 값은 있을 수 없는 값인데 최신 값 자리를 차지한다.
    """
    valid = [point for point in points if math.isfinite(point.value) and point.date <= today]
    if len(valid) != len(points):
        logger.warning(
            "거시지표 %s: 유한수가 아니거나 날짜가 오늘보다 뒤인 값 %d건을 버립니다",
            code,
            len(points) - len(valid),
        )
    return valid


def _store(session: Session, series_id: int, points: list[domain.MacroPoint]) -> int:
    """받은 값을 `(series_id, date)`로 넣거나 덮어쓰고 그 행 수를 돌려준다. 커밋하지 않는다.

    받은 범위 안에서 새 결과에 없는 날짜의 행은 지우지 않는다. 재무는 정정으로 사라진 행을
    지우지만(회계 기간의 표기가 바뀐다), 거시지표는 날짜가 바뀌지 않고 제공자가 가끔 한 날을
    빠뜨릴 뿐이라 지우면 받아 둔 값을 잃는다.
    """
    # 같은 날짜가 두 번 오면 뒤의 것을 쓴다
    received = {point.date: point.value for point in points}
    if not received:
        return 0
    stored = {
        row.date: row
        for row in session.scalars(
            select(models.MacroValue).where(
                models.MacroValue.series_id == series_id,
                models.MacroValue.date >= min(received),
            )
        )
    }
    for date, value in received.items():
        row = stored.get(date)
        if row is None:
            session.add(models.MacroValue(series_id=series_id, date=date, value=value))
        else:
            row.value = value
    return len(received)
