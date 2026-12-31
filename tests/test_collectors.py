import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from alpha_desk.collectors import KST, MARKET_ZONES, expected_day
from alpha_desk.domain import Market

NEW_YORK = ZoneInfo("America/New_York")


def test_market_zones_are_seoul_and_new_york() -> None:
    assert MARKET_ZONES == {Market.KR: KST, Market.US: NEW_YORK}


@pytest.mark.parametrize(
    ("local", "expected"),
    [
        ((2026, 12, 30, 15, 59), dt.date(2026, 12, 29)),  # 수요일 마감 1분 전: 전 거래일
        ((2026, 12, 30, 16, 0), dt.date(2026, 12, 30)),  # 수요일 16:00 정각: 그날
        ((2026, 12, 30, 19, 0), dt.date(2026, 12, 30)),  # 브리핑 시각
        ((2026, 12, 31, 1, 0), dt.date(2026, 12, 30)),  # 자정을 넘긴 새벽
        ((2026, 12, 25, 16, 0), dt.date(2026, 12, 25)),  # 금요일 마감
        ((2026, 12, 26, 12, 0), dt.date(2026, 12, 25)),  # 토요일
        ((2026, 12, 27, 23, 0), dt.date(2026, 12, 25)),  # 일요일
        ((2026, 12, 28, 7, 0), dt.date(2026, 12, 25)),  # 월요일 아침: 앞선 금요일
        ((2026, 12, 28, 15, 59), dt.date(2026, 12, 25)),  # 월요일 마감 1분 전
        ((2026, 12, 28, 16, 0), dt.date(2026, 12, 28)),  # 월요일 16:00
    ],
)
def test_expected_day_kr_changes_at_1600_seoul(
    local: tuple[int, int, int, int, int], expected: dt.date
) -> None:
    now = dt.datetime(*local, tzinfo=KST).astimezone(dt.UTC)

    assert expected_day(Market.KR, now) == expected


@pytest.mark.parametrize(
    ("korea", "expected"),
    [
        # 겨울(EST): 한국시간 08:00은 뉴욕 전날 18:00이다
        ((2026, 12, 30, 8, 0), dt.date(2026, 12, 29)),  # 수요일 아침: 화요일 장
        ((2026, 12, 26, 8, 0), dt.date(2026, 12, 25)),  # 토요일 아침: 금요일 장
        # 여름(EDT): 한국시간 08:00은 뉴욕 전날 19:00이다
        ((2026, 7, 1, 8, 0), dt.date(2026, 6, 30)),  # 수요일 아침: 화요일 장
        ((2026, 7, 4, 8, 0), dt.date(2026, 7, 3)),  # 토요일 아침: 금요일 장
        # 주말: 뉴욕이 토요일·일요일이면 앞선 금요일이다
        ((2026, 12, 27, 8, 0), dt.date(2026, 12, 25)),  # 일요일 아침(뉴욕 토요일 18:00)
        ((2026, 12, 28, 8, 0), dt.date(2026, 12, 25)),  # 월요일 아침(뉴욕 일요일 18:00)
        ((2026, 7, 6, 8, 0), dt.date(2026, 7, 3)),  # 여름의 월요일 아침
    ],
)
def test_expected_day_us_at_0800_korea_time(
    korea: tuple[int, int, int, int, int], expected: dt.date
) -> None:
    now = dt.datetime(*korea, tzinfo=KST).astimezone(dt.UTC)

    assert expected_day(Market.US, now) == expected


@pytest.mark.parametrize(
    ("utc", "expected"),
    [
        # 겨울의 뉴욕 16:00은 21:00 UTC다
        ((2026, 12, 29, 20, 59), dt.date(2026, 12, 28)),
        ((2026, 12, 29, 21, 0), dt.date(2026, 12, 29)),
        # 여름의 뉴욕 16:00은 20:00 UTC다. 같은 UTC 시각이 겨울에는 아직 마감 전이다
        ((2026, 6, 30, 19, 59), dt.date(2026, 6, 29)),
        ((2026, 6, 30, 20, 0), dt.date(2026, 6, 30)),
        ((2026, 12, 29, 20, 0), dt.date(2026, 12, 28)),
        # 서머타임이 시작한 다음 날(3월 9일 월요일)과 끝난 다음 날(11월 2일 월요일)
        ((2026, 3, 9, 19, 59), dt.date(2026, 3, 6)),
        ((2026, 3, 9, 20, 0), dt.date(2026, 3, 9)),
        ((2026, 11, 2, 20, 59), dt.date(2026, 10, 30)),
        ((2026, 11, 2, 21, 0), dt.date(2026, 11, 2)),
    ],
)
def test_expected_day_us_changes_at_1600_new_york(
    utc: tuple[int, int, int, int, int], expected: dt.date
) -> None:
    now = dt.datetime(*utc, tzinfo=dt.UTC)

    assert now.astimezone(NEW_YORK).hour in (15, 16)
    assert expected_day(Market.US, now) == expected
