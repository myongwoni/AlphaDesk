"""기업 목록 캐시 파일. 기업 조회 어댑터(DART, EDGAR)가 함께 쓴다."""

import datetime as dt
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_AGE = dt.timedelta(days=7)

type Companies = dict[str, dict[str, str]]  # `{종목 코드: {항목: 값}}`


def read_companies(
    path: Path, now: dt.datetime, adapter: str, fields: tuple[str, ...]
) -> Companies | None:
    """저장해 둔 기업 목록. 없거나 7일이 지났거나 읽을 수 없으면 `None`이다.

    `fields`는 회사마다 있어야 하는 항목이다. 모양이 다른 파일을 그대로 쓰면 조회가
    유효 기간 내내 실패하므로 없는 것으로 보고 다시 받게 한다.
    """
    if not path.exists():
        return None
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        fetched_at = dt.datetime.fromisoformat(saved["fetched_at"])
        companies = saved["companies"]
        if fetched_at.tzinfo is None:
            raise ValueError("fetched_at에 시간대가 없습니다")
        if not isinstance(companies, dict) or not companies:
            raise ValueError("companies가 비어 있거나 객체가 아닙니다")
        for code, company in companies.items():
            if not isinstance(company, dict) or not all(
                isinstance(company.get(field), str) and company[field] for field in fields
            ):
                raise ValueError(f"{code}의 항목({', '.join(fields)})이 없거나 문자열이 아닙니다")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("%s 기업 목록 캐시를 읽지 못해 다시 받습니다: %s", adapter, exc)
        return None
    age = now - fetched_at
    # 시계가 뒤로 간 경우(받은 시각이 미래)도 다시 받는다
    if age > MAX_AGE or age < dt.timedelta(0):
        return None
    return companies


def write_companies(path: Path, now: dt.datetime, adapter: str, companies: Companies) -> None:
    """기업 목록을 받은 시각과 함께 저장한다. 실패해도 경고만 남긴다."""
    saved = {"fetched_at": now.astimezone(dt.UTC).isoformat(), "companies": companies}
    temporary = path.with_name(path.name + ".part")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 쓰다 만 파일이 남지 않게 옆에 쓴 뒤 바꿔 놓는다
        temporary.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError as exc:
        # 조회 결과는 이미 있으므로 실패로 치지 않는다. 다음 조회에서 다시 받는다
        logger.warning("%s 기업 목록 캐시를 저장하지 못했습니다: %s", adapter, exc)
