"""어댑터 계약 테스트 묶음. 어댑터 명세(DG01) 7절의 여섯 상황을 검사한다.

어댑터에 묶이지 않는다. 어댑터별 테스트가 상황에 맞는 응답 표본으로 어댑터를 준비하고,
그 어댑터의 메서드를 부르는 함수(`call`)를 넘긴다. 실제 호출은 하지 않는다.
"""

from collections.abc import Callable, Sequence
from operator import attrgetter
from typing import Any

import pytest

from alpha_desk.domain import AuthError, FormatChangedError, TemporaryError

RETRIES = 3  # 일시 장애에 다시 부르는 횟수(어댑터 명세 1절)

Call = Callable[[], Sequence[Any]]
Key = Callable[[Any], Any]

by_date: Key = attrgetter("date")
# 공시와 재무는 `date`가 없어 `key`로 아래 둘을 넘긴다. 어댑터의 정렬 순서와 같다
by_filing: Key = attrgetter("filed_at", "source_id")
by_period: Key = attrgetter("period_end", "fiscal_period", "account")


def check_normal(call: Call, item_type: type, count: int, key: Key = by_date) -> list[Any]:
    """정상 응답: 공통 형식으로 변환되고 `key` 오름차순이며 중복이 없다. 결과를 돌려준다."""
    items = list(call())
    assert len(items) == count
    assert all(type(item) is item_type for item in items)
    keys = [key(item) for item in items]
    assert keys == sorted(set(keys))
    return items


def check_missing_field(call: Call) -> FormatChangedError:
    """필수 항목이 빠진 응답: `FormatChangedError`."""
    with pytest.raises(FormatChangedError) as info:
        call()
    return info.value


def check_temporary(call: Call, attempts: Callable[[], int]) -> TemporaryError:
    """한도 초과, 서버 오류: 재시도 후 `TemporaryError`. `attempts`는 제공자를 부른 횟수다."""
    with pytest.raises(TemporaryError) as info:
        call()
    assert attempts() == 1 + RETRIES
    return info.value


def check_auth(call: Call) -> AuthError:
    """인증 실패: `AuthError`."""
    with pytest.raises(AuthError) as info:
        call()
    return info.value


def check_empty(call: Call) -> None:
    """결과 없음: 오류가 아니라 빈 목록."""
    assert call() == []


def check_paged(
    call: Call, item_type: type, count: int, pages: Callable[[], int], key: Key = by_date
) -> list[Any]:
    """여러 번 나눠 오는 응답: 모두 합쳐 한 번에 반환한다. `pages`는 받은 쪽 수다."""
    items = check_normal(call, item_type, count, key)
    assert pages() > 1
    return items
