"""운영 설정값. DB의 `setting` 테이블에 JSON으로 저장한다."""

import copy
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from alpha_desk.models import Setting

# 키와 초기값. 나머지 키는 쓰는 마일스톤에서 더한다.
DEFAULTS: dict[str, Any] = {
    "retention.collect_run_days": None,
    # 뉴스 보관 일수. 게시된 지 이 일수가 지난 뉴스를 지운다. `None`이면 지우지 않는다
    "retention.news_days": 90,
    # 남겨 둘 DB 백업 파일 수. 새 백업이 성공하면 오래된 파일을 지운다. `None`이면 지우지 않는다
    "retention.backup_count": 14,
    "backfill.years": 5,
    # 공시를 처음 받을 때 거슬러 올라가는 일수
    "backfill.disclosure_days": 365,
    # 저장하지 않는 공시. 키는 어댑터 이름이고, 제목에 이 글자가 들어 있는 것을 뺀다
    "disclosure.exclude": {"dart": ["임원ㆍ주요주주특정증권등소유상황보고서"]},
    # 받을 서식. 목록이 있는 어댑터는 서식이 이 가운데 하나인 공시만 저장한다(정정본 `/A` 포함).
    # 미국은 서식이 수백 가지이고 채권 발행 서류(`424B2`)가 대부분인 회사가 있어 받을 것을 정한다
    "disclosure.include": {
        "edgar": [
            "10-K",
            "10-Q",
            "8-K",
            "SCHEDULE 13D",
            "SCHEDULE 13G",
            "SC 13D",
            "SC 13G",
            "DEF 14A",
            "S-1",
            "S-3",
            "S-4",
            "6-K",
            "20-F",
            "40-F",
        ]
    },
    # 데이터 종류별 어댑터 순서. `{시장}_INDEX`가 있으면 그 시장의 지수는 이 순서를 쓴다
    "route.daily_bars": {"KR": ["kiwoom"], "US": ["kiwoom", "yahoo"], "US_INDEX": ["yahoo"]},
    "route.investor_flows": {"KR": ["kiwoom"]},
    "route.disclosures": {"KR": ["dart"], "US": ["edgar"]},
    "route.financials": {"KR": ["dart"], "US": ["edgar"]},
    "route.news": {"KR": ["naver"], "US": ["finnhub"]},
    # 테마는 국장만 받는다. 미국 ETF 그룹과 사용자 정의 그룹은 일봉으로 계산한다
    "route.sectors": {"KR": ["kiwoom"]},
    # 주도 섹터 판정(DG04). 판정 기간(거래일), 신규 진입 순위, 기존 주도 섹터의 유지 순위
    "leading.periods": [20, 60],
    "leading.top_n": 5,
    "leading.keep_rank": 8,
    # 테마가 판정 대상이 되는 최소 구성 종목 수. ETF 그룹과 사용자 정의 그룹에는 적용하지 않는다
    "leading.min_members": 3,
    # 겹침으로 보는 구성 종목 비율(%), 겹침 제거에 넣는 후보 그룹 수, 시장별로 비교할 지수
    "leading.overlap_pct": 50,
    "leading.candidate_count": 20,
    "leading.benchmark": {"KR": "KOSPI", "US": "SPX"},
    # 주도주 후보로 추리는 수익률 상위 종목 수, 섹터마다 뽑는 주도주 수
    "leading.stock_pool": 5,
    "leading.stocks_per_sector": 3,
    # 당일 강세 섹터 개수
    "strong.top_n": 5,
    # 제목 판정에 더 쓰는 별칭. `{"US:GOOGL": ["Google"]}`처럼 `시장:코드`별 목록이다
    "news.aliases": {},
    # 시장별로 브리핑과 대시보드에 싣는 거시지표의 코드와 순서(메시지 명세 2.1절)
    "briefing.macro": {
        "KR": ["USD_KRW", "KR_BOND_3Y", "GOLD", "WTI"],
        "US": ["US_BOND_10Y", "DXY", "VIX", "WTI", "GOLD"],
    },
    # AI에 보내는 종목별 뉴스 수
    "briefing.news_per_symbol": 5,
    # 급등락 알림 기준(%), 이보다 오래된 공시는 알리지 않는 시간, 표에 방향 이모지를 붙일지
    "alert.move_pct": 5,
    "alert.disclosure_max_age_hours": 72,
    "alert.table_emoji": True,
    # 거시지표 화면에 보여 줄 다가오는 기간과 지난 기간, 브리핑에 실을 기간(일)
    "event.upcoming_days": 60,
    "event.past_days": 30,
    "event.briefing_days": 7,
    # 자동으로 받을 발표. `source_code`는 그 출처가 쓰는 발표 이름이나 번호 그대로다.
    # `note`는 어댑터가 시각을 주지 않을 때 쓰는 기본 메모다. 목록에서 빼면 받지 않는다
    "event.releases": [
        {
            "key": "cpi",
            "title": "미국 소비자물가",
            "adapter": "bls",
            "source_code": "Consumer Price Index",
            "importance": "high",
            "related": ["US_CPI", "US_BOND_10Y"],
            "note": None,
        },
        {
            "key": "employment",
            "title": "미국 고용 보고서",
            "adapter": "bls",
            "source_code": "Employment Situation",
            "importance": "high",
            "related": ["US_BOND_10Y", "DXY"],
            "note": None,
        },
        {
            "key": "gdp",
            "title": "미국 GDP",
            "adapter": "bea",
            "source_code": "Gross Domestic Product",
            "importance": "normal",
            "related": ["US_BOND_10Y"],
            "note": None,
        },
        {
            "key": "pce",
            "title": "미국 개인소비지출 물가",
            "adapter": "bea",
            "source_code": "Personal Income and Outlays",
            "importance": "normal",
            "related": ["US_BOND_10Y"],
            "note": None,
        },
        {
            "key": "retail",
            "title": "미국 소매판매",
            "adapter": "fred",
            "source_code": "9",
            "importance": "normal",
            "related": ["US_BOND_10Y"],
            "note": "한국시간 22:30 (서머타임 21:30)",
        },
    ],
    # 규칙으로 계산할 이벤트. 날짜는 `day`(매월 그 날) 또는 `nth`와 `weekday`(매월 n번째 요일)로
    # 적는다. `quarter_end`가 있으면 3·6·9·12월에는 그 값으로 덮어쓴다(동시만기일)
    "event.rules": [
        {
            "key": "kr_option_expiry",
            "title": "한국 옵션 만기일",
            "region": "KR",
            "category": "market",
            "importance": "normal",
            "related": [],
            "note": None,
            "nth": 2,
            "weekday": "thu",
            "quarter_end": {"title": "한국 선물·옵션 동시만기일", "importance": "high"},
        },
        {
            "key": "us_option_expiry",
            "title": "미국 옵션 만기일",
            "region": "US",
            "category": "market",
            "importance": "normal",
            "related": [],
            "note": None,
            "nth": 3,
            "weekday": "fri",
        },
        {
            "key": "kr_trade",
            "title": "한국 수출입동향",
            "region": "KR",
            "category": "data",
            "importance": "normal",
            "related": ["USD_KRW"],
            "note": None,
            "day": 1,
        },
    ],
}


@dataclass(frozen=True)
class Rule:
    """기준 화면에서 바꾸는 키의 형과 범위(양 끝 포함). 목록은 시장마다의 항목 수다."""

    kind: type
    low: float = 0
    high: float = 0


# 관리의 기준 화면에서 바꾸는 키(DG02 4절). 여기에 없는 키는 화면에서 바꾸지 않는다.
# 여러 키에 걸친 조건(`top_n ≤ keep_rank ≤ candidate_count` 등)은 화면(`web/admin.py`)이 본다
EDITABLE: dict[str, Rule] = {
    "leading.top_n": Rule(int, 1, 20),
    "leading.keep_rank": Rule(int, 1, 30),
    "leading.candidate_count": Rule(int, 5, 100),
    "leading.min_members": Rule(int, 1, 50),
    "leading.overlap_pct": Rule(int, 1, 100),
    "leading.stock_pool": Rule(int, 1, 100),
    "leading.stocks_per_sector": Rule(int, 1, 10),
    "strong.top_n": Rule(int, 1, 20),
    "briefing.news_per_symbol": Rule(int, 1, 10),
    "briefing.macro": Rule(list, 0, 10),
    "event.briefing_days": Rule(int, 1, 30),
    "event.upcoming_days": Rule(int, 1, 365),
    "event.past_days": Rule(int, 1, 365),
    "alert.move_pct": Rule(float, 0.5, 30),
    "alert.disclosure_max_age_hours": Rule(int, 1, 720),
    "alert.table_emoji": Rule(bool),
}


def value_error(key: str, value: Any) -> str | None:
    """기준 화면에서 받은 값이 그 키의 형과 범위에 맞지 않으면 그 이유, 맞으면 `None`이다.

    `briefing.macro`는 한 시장의 코드 목록을 넘긴다. 코드가 실제로 있는지는 보지 않는다.
    """
    rule = EDITABLE[key]
    if rule.kind is bool:
        return None if isinstance(value, bool) else "켜짐·꺼짐만 받습니다"
    if rule.kind is list:
        if not isinstance(value, list) or not all(isinstance(code, str) for code in value):
            return "코드의 목록이어야 합니다"
        if not rule.low <= len(value) <= rule.high:
            return f"{rule.high:g}개까지입니다"
        repeated = [code for code, count in Counter(value).items() if count > 1]
        return f"중복된 코드가 있습니다: {', '.join(repeated)}" if repeated else None
    # `True`는 파이썬에서 정수이기도 하다. 숫자 칸에 참·거짓이 들어오지 않게 먼저 거른다
    numeric = (int,) if rule.kind is int else (int, float)
    if isinstance(value, bool) or not isinstance(value, numeric):
        return _range_text(rule)
    return None if rule.low <= value <= rule.high else _range_text(rule)


def _range_text(rule: Rule) -> str:
    return f"{rule.low:g}~{rule.high:g}의 {'정수' if rule.kind is int else '숫자'}입니다"


def _check_key(key: str) -> None:
    if key not in DEFAULTS:
        raise KeyError(f"알 수 없는 설정 키: {key}")


def get(session: Session, key: str) -> Any:
    """설정값을 돌려준다. DB에 없으면 초기값이다.

    초기값은 복사해서 준다. 받은 목록이나 사전을 고쳐도 초기값 표가 바뀌지 않는다.
    """
    _check_key(key)
    row = session.get(Setting, key)
    return copy.deepcopy(DEFAULTS[key]) if row is None else json.loads(row.value)


def put(session: Session, key: str, value: Any) -> None:
    """설정값을 저장한다. 커밋은 부르는 쪽에서 한다."""
    _check_key(key)
    row = session.get(Setting, key)
    if row is None:
        row = Setting(key=key)
        session.add(row)
    row.value = json.dumps(value, ensure_ascii=False)
    row.updated_at = datetime.now(UTC)
