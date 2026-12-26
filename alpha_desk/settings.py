"""운영 설정값. DB의 `setting` 테이블에 JSON으로 저장한다."""

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from alpha_desk.models import Setting

# 키와 초기값. 나머지 키는 쓰는 마일스톤에서 더한다.
DEFAULTS: dict[str, Any] = {
    "retention.collect_run_days": None,
    "backfill.years": 5,
    # 데이터 종류별 어댑터 순서. `{시장}_INDEX`가 있으면 그 시장의 지수는 이 순서를 쓴다
    "route.daily_bars": {"KR": ["kiwoom"], "US": ["kiwoom", "yahoo"], "US_INDEX": ["yahoo"]},
    "route.investor_flows": {"KR": ["kiwoom"]},
}


def _check_key(key: str) -> None:
    if key not in DEFAULTS:
        raise KeyError(f"알 수 없는 설정 키: {key}")


def get(session: Session, key: str) -> Any:
    """설정값을 돌려준다. DB에 없으면 초기값이다."""
    _check_key(key)
    row = session.get(Setting, key)
    return DEFAULTS[key] if row is None else json.loads(row.value)


def put(session: Session, key: str, value: Any) -> None:
    """설정값을 저장한다. 커밋은 부르는 쪽에서 한다."""
    _check_key(key)
    row = session.get(Setting, key)
    if row is None:
        row = Setting(key=key)
        session.add(row)
    row.value = json.dumps(value, ensure_ascii=False)
    row.updated_at = datetime.now(UTC)
