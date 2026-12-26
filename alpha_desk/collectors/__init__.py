"""수집 작업. 작업 함수가 받는 값과 돌려주는 값을 여기에 둔다.

작업 실행 틀(`scheduler.py`)이 이 계층을 부른다. 두 형식을 여기에 두어야 서로 가져오지 않는다.
"""

import datetime as dt
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from alpha_desk.config import Config
from alpha_desk.domain import ErrorKind


@dataclass(frozen=True)
class JobContext:
    config: Config
    session_factory: sessionmaker[Session]


@dataclass(frozen=True)
class JobResult:
    row_count: int = 0
    failed_targets: tuple[str, ...] = ()
    adapters: tuple[str, ...] = ()  # 쓴 어댑터 이름. 수집 이력의 `adapter`에 쉼표로 이어 적는다
    # 실패한 대상의 오류 종류. 여럿이면 `ERROR_KIND_ORDER`에서 앞선 것이다.
    # 형식 변경은 다른 어댑터가 대신 받아 실패 대상이 없어도 남긴다(어댑터 명세 5절)
    error_kind: ErrorKind | None = None
    raw_response: str | None = None  # 형식 변경 오류의 원본 응답


# 오류 종류가 여럿일 때 수집 이력에 남길 순서
ERROR_KIND_ORDER = (
    ErrorKind.FORMAT_CHANGED,
    ErrorKind.AUTH,
    ErrorKind.TEMPORARY,
    ErrorKind.NOT_SUPPORTED,
)


def years_before(day: dt.date, years: int) -> dt.date:
    """과거 적재를 시작할 날짜."""
    try:
        return day.replace(year=day.year - years)
    except ValueError:  # 2월 29일에서 평년으로 가는 경우
        return day.replace(year=day.year - years, day=28)


def merge_results(*results: JobResult) -> JobResult:
    """한 작업이 차례로 실행한 단계들의 결과를 하나로 합친다.

    오류 종류와 원본 응답은 `ERROR_KIND_ORDER`에서 앞선 것을 쓰고, 같으면 먼저 나온 것을 쓴다.
    같은 대상이 여러 단계에서 실패하면 한 번만 남긴다.
    """
    failed = [result for result in results if result.error_kind in ERROR_KIND_ORDER]
    failed.sort(key=lambda result: ERROR_KIND_ORDER.index(result.error_kind))  # 안정 정렬
    targets = (target for result in results for target in result.failed_targets)
    return JobResult(
        row_count=sum(result.row_count for result in results),
        failed_targets=tuple(dict.fromkeys(targets)),
        adapters=tuple(dict.fromkeys(name for result in results for name in result.adapters)),
        error_kind=failed[0].error_kind if failed else None,
        raw_response=next((r.raw_response for r in failed if r.raw_response is not None), None),
    )
