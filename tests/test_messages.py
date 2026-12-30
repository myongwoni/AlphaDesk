import datetime as dt
from types import SimpleNamespace

import pytest

from alpha_desk import messages, web
from alpha_desk.domain import Market, SymbolKind
from alpha_desk.messages import DisclosureAlert, MoveRow

UTC = dt.UTC
# 한국시간 2026-12-24 15:42
FILED_AT = dt.datetime(2026, 12, 24, 6, 42, tzinfo=UTC)


def disclosure(**changes: object) -> DisclosureAlert:
    values: dict[str, object] = {
        "name": "종목A",
        "code": "000000",
        "title": "단일판매·공급계약체결",
        "filed_at": FILED_AT,
        "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=1",
    }
    return DisclosureAlert(**{**values, **changes})


def move(name: str, change_pct: float, close: float, ratio: float | None = None) -> MoveRow:
    return MoveRow(
        name=name, change_pct=change_pct, close=close, currency="KRW", volume_ratio=ratio
    )


# --- 공시 ---


def test_disclosure_message_without_form_type() -> None:
    message = messages.disclosure_message(disclosure())

    assert message.title == "📢 공시 · 종목A (000000)"
    assert len(message.sections) == 1
    section = message.sections[0]
    assert section.heading is None
    assert section.is_table is False
    assert section.lines == ("단일판매·공급계약체결", "접수 2026-12-24 15:42")
    assert message.url == "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=1"


def test_disclosure_message_with_form_type() -> None:
    message = messages.disclosure_message(disclosure(title="Quarterly report", form_type="10-Q"))

    assert message.sections[0].lines[0] == "[10-Q] Quarterly report"


def test_disclosure_message_date_only_when_kst_midnight() -> None:
    # 한국시간 12-24 0시 정각은 UTC로 12-23 15:00이다
    filed_at = dt.datetime(2026, 12, 23, 15, 0, tzinfo=UTC)

    message = messages.disclosure_message(disclosure(filed_at=filed_at))

    assert message.sections[0].lines[1] == "접수 2026-12-24"


def test_disclosure_message_utc_midnight_keeps_time() -> None:
    filed_at = dt.datetime(2026, 12, 24, 0, 0, tzinfo=UTC)

    message = messages.disclosure_message(disclosure(filed_at=filed_at))

    assert message.sections[0].lines[1] == "접수 2026-12-24 09:00"


@pytest.mark.parametrize("url", ["javascript:alert(1)", "ftp://example.com/a", "", None])
def test_disclosure_message_drops_non_http_url(url: str | None) -> None:
    assert messages.disclosure_message(disclosure(url=url)).url is None


def test_disclosure_message_naive_time_rejected() -> None:
    with pytest.raises(ValueError, match="시간대"):
        messages.disclosure_message(disclosure(filed_at=dt.datetime(2026, 12, 24, 6, 42)))


# --- 급등락 ---


def test_move_message_title_and_lines() -> None:
    rows = [move("종목D", -6.1, 23_150, 1.8), move("종목A", 7.25, 412_500, 2.3)]

    message = messages.move_message(Market.KR, dt.date(2026, 12, 24), rows, table_emoji=True)

    assert message.title == "🚨 급등락 · 국장 2026-12-24 (목)"
    assert message.url is None
    assert len(message.sections) == 1
    section = message.sections[0]
    assert section.heading == "(등락률 · 종가 · 20일 평균 대비 거래량)"
    assert section.is_table is True
    # 메시지 명세 3.2절의 예시와 같다. 등락률이 높은 순이다
    assert section.lines == (
        "🔴 +7.25%  412,500  x2.3  종목A",
        "🔵 -6.10%   23,150  x1.8  종목D",
    )


def test_move_message_without_emoji() -> None:
    rows = [move("종목A", 7.25, 412_500, 2.3), move("종목D", -6.1, 23_150, 1.8)]

    message = messages.move_message(Market.KR, dt.date(2026, 12, 24), rows, table_emoji=False)

    assert message.sections[0].lines == (
        "+7.25%  412,500  x2.3  종목A",
        "-6.10%   23,150  x1.8  종목D",
    )


def test_move_message_aligns_each_column() -> None:
    rows = [
        MoveRow(name="AAA", change_pct=12.5, close=1_234.5, currency="USD", volume_ratio=10.25),
        MoveRow(name="BBB", change_pct=5.0, close=9.99, currency="USD"),
        MoveRow(name="CCC", change_pct=-5.5, close=100.0, currency="USD", volume_ratio=0.5),
    ]

    message = messages.move_message(Market.US, dt.date(2026, 12, 23), rows, table_emoji=False)

    assert message.title == "🚨 급등락 · 미장 2026-12-23 (수)"
    # 배수가 없으면 `-`이고, 열마다 가장 긴 값에 맞춰 오른쪽 정렬한다
    assert message.sections[0].lines == (
        "+12.50%  1,234.50  x10.3  AAA",
        " +5.00%      9.99      -  BBB",
        " -5.50%    100.00   x0.5  CCC",
    )


def test_move_message_direction_follows_rounded_value() -> None:
    rows = [move("오름", 0.005, 100), move("보합", -0.004, 100), move("내림", -0.005, 100)]

    message = messages.move_message(Market.KR, dt.date(2026, 12, 24), rows, table_emoji=True)

    assert message.sections[0].lines == (
        "🔴 +0.01%  100  -  오름",
        "⚪  0.00%  100  -  보합",
        "🔵 -0.01%  100  -  내림",
    )


def test_move_message_same_pct_keeps_given_order() -> None:
    rows = [move("먼저", 5.0, 100), move("나중", 5.004, 100)]

    message = messages.move_message(Market.KR, dt.date(2026, 12, 24), rows, table_emoji=False)

    assert [line.split()[-1] for line in message.sections[0].lines] == ["먼저", "나중"]


# --- 형식 변경 ---


def test_format_changed_message() -> None:
    message = messages.format_changed_message("kiwoom", "국내 수집", "필수 항목 누락: cur_prc")

    assert message.title == "⚠️ 형식 변경 · kiwoom · 국내 수집"
    assert message.url is None
    assert len(message.sections) == 1
    assert message.sections[0].is_table is False
    assert message.sections[0].heading is None
    assert message.sections[0].lines == (
        "필수 항목 누락: cur_prc",
        "이 어댑터의 응답을 쓰지 못했습니다. 원본 응답은 관리 화면의 수집 이력에 있습니다.",
    )


def test_format_changed_message_cuts_long_cause() -> None:
    message = messages.format_changed_message("dart", "국내 공시", "가" * 201)

    cause = message.sections[0].lines[0]
    assert len(cause) == 200
    assert cause == "가" * 199 + "…"
    assert messages.format_changed_message("dart", "국내 공시", "가" * 200).sections[0].lines[
        0
    ] == ("가" * 200)


def test_format_changed_message_joins_cause_lines() -> None:
    message = messages.format_changed_message("dart", "국내 공시", "첫 줄\n  둘째 줄")

    assert message.sections[0].lines[0] == "첫 줄 둘째 줄"


def test_format_changed_message_empty_cause() -> None:
    message = messages.format_changed_message("dart", "국내 공시", "  ")

    assert message.sections[0].lines == (messages.FORMAT_CHANGED_NOTE,)


# --- 시험 ---


def test_trial_message() -> None:
    message = messages.trial_message(FILED_AT, table_emoji=True)

    assert message.title == "🧪 alpha-desk 알림 시험"
    assert message.url is None
    text, table = message.sections
    assert text.is_table is False
    assert text.heading is None
    assert text.lines == ("보낸 시각 2026-12-24 15:42",)
    assert table.is_table is True
    assert table.heading == "(등락률 · 종가 · 20일 평균 대비 거래량)"
    # 급등락 표와 같은 조립을 쓰므로 등락률이 높은 순이다
    assert table.lines == (
        "🔴 +7.25%   412,500  x2.3  상승 종목",
        "⚪  0.00%  1,234.50     -  보합 종목",
        "🔵 -6.10%    23,150  x1.8  하락 종목",
    )


def test_trial_message_without_emoji() -> None:
    message = messages.trial_message(FILED_AT, table_emoji=False)

    assert message.sections[1].lines == (
        "+7.25%   412,500  x2.3  상승 종목",
        " 0.00%  1,234.50     -  보합 종목",
        "-6.10%    23,150  x1.8  하락 종목",
    )


# --- 표기: 화면과 같은 글자 ---

PCT_VALUES = [4.995, -4.995, 5.0, -0.004, 0.004, 0.005, -0.005, 0.0, 7.25, -6.1, 123.456, 1.005]
PRICE_VALUES = [412_500, 23_150.5, 0.5, 1.5, 2.5, 1_234.565, 99.995, 0.004, 1_000_000]


@pytest.mark.parametrize("value", PCT_VALUES)
def test_format_pct_matches_web(value: float) -> None:
    assert messages.format_pct(value) == web.format_pct(value)


def test_format_pct_boundaries() -> None:
    assert messages.format_pct(4.995) == "+5.00%"
    assert messages.format_pct(-0.004) == "0.00%"
    assert messages.format_pct(7.25) == "+7.25%"


@pytest.mark.parametrize("value", PRICE_VALUES)
@pytest.mark.parametrize("currency", ["KRW", "USD"])
def test_format_price_matches_web(value: float, currency: str) -> None:
    symbol = SimpleNamespace(kind=SymbolKind.STOCK, currency=currency)

    assert messages.format_price(value, currency) == web.format_price(value, symbol)


def test_format_price_examples() -> None:
    assert messages.format_price(412_500, "KRW") == "412,500"
    assert messages.format_price(2.5, "KRW") == "3"  # 짝수 반올림이면 2가 된다
    assert messages.format_price(1_234.565, "USD") == "1,234.57"


@pytest.mark.parametrize("value", [*PCT_VALUES, 2.25, 2.35])
def test_round_half_up_matches_web(value: float) -> None:
    for digits in (0, 1, 2):
        assert messages.round_half_up(value, digits) == web.round_half_up(value, digits)


@pytest.mark.parametrize("value", PCT_VALUES)
def test_direction_emoji_matches_web_direction(value: float) -> None:
    expected = {"up": "🔴", "down": "🔵", "flat": "⚪"}[web.direction(value)]

    assert messages.direction_emoji(value) == expected


def test_format_ratio() -> None:
    assert messages.format_ratio(2.25) == "x2.3"
    assert messages.format_ratio(None) == "-"


def test_format_day_and_kst() -> None:
    assert messages.format_day(dt.date(2026, 12, 24)) == "2026-12-24 (목)"
    assert messages.format_day(dt.date(2026, 12, 27)) == "2026-12-27 (일)"
    # 한국시간으로 날짜가 넘어간다
    late = dt.datetime(2026, 12, 24, 15, 30, tzinfo=UTC)
    assert messages.format_kst(late) == "2026-12-25 00:30"
