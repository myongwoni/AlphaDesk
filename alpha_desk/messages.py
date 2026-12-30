"""알림 메시지 조립. 값을 받아 `Message`를 만드는 순수 함수만 둔다. 메시지 명세(DG05) 1절·3절.

DB와 어댑터를 모른다. 채널별 서식과 분할은 `adapters/notify.py`가 한다.
"""

import datetime as dt
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from alpha_desk.domain import Market, Message, MessageSection

KST = ZoneInfo("Asia/Seoul")
WEEKDAYS = "월화수목금토일"
MARKET_LABELS = {Market.KR: "국장", Market.US: "미장"}
EMOJI_UP, EMOJI_DOWN, EMOJI_FLAT = "🔴", "🔵", "⚪"
MOVE_HEADING = "(등락률 · 종가 · 20일 평균 대비 거래량)"
FORMAT_CHANGED_NOTE = (
    "이 어댑터의 응답을 쓰지 못했습니다. 원본 응답은 관리 화면의 수집 이력에 있습니다."
)
CAUSE_MAX_CHARS = 200
TEST_TITLE = "🧪 alpha-desk 알림 시험"


# --- 입력 자료형 (ORM 객체를 받지 않는다. 부르는 쪽이 바꿔 넘긴다) ---


@dataclass(frozen=True, kw_only=True, slots=True)
class DisclosureAlert:
    """공시 알림 1건. `filed_at`은 시간대가 붙은 UTC다."""

    name: str  # 종목 이름
    code: str  # 종목 코드
    title: str
    form_type: str | None = None
    filed_at: dt.datetime
    url: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class MoveRow:
    """급등락 표의 한 줄. 가격의 자릿수는 통화로 정한다(원화 0, 그 밖은 2)."""

    name: str
    change_pct: float  # 직전 봉 종가 대비 등락률(%)
    close: float
    currency: str
    volume_ratio: float | None = None  # 20일 평균 대비 거래량 배수


# --- 표기 (화면의 `web.format_pct`, `web.format_price`와 같은 글자가 나와야 한다) ---


def round_half_up(value: float, digits: int = 0) -> Decimal:
    """표시용 반올림(사사오입). 반올림한 값이 0이면 부호를 뗀다."""
    rounded = Decimal(str(value)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return rounded if rounded else abs(rounded)


def format_pct(value: float) -> str:
    """비율(%). 부호를 붙여 소수 둘째 자리까지 쓴다. 0은 부호 없이 쓴다."""
    rounded = round_half_up(value, 2)
    return "0.00%" if rounded == 0 else f"{rounded:+.2f}%"


def format_price(value: float, currency: str) -> str:
    """가격. 원화는 쉼표를 넣은 정수, 그 밖의 통화는 소수 둘째 자리다."""
    digits = 0 if currency == "KRW" else 2
    return f"{round_half_up(value, digits):,.{digits}f}"


def format_ratio(value: float | None) -> str:
    """거래량 배수. `x2.3`처럼 소수 첫째 자리까지 쓰고 없으면 `-`다."""
    return "-" if value is None else f"x{round_half_up(value, 1):.1f}"


def direction_emoji(value: float) -> str:
    """방향 이모지. 글자와 어긋나지 않도록 적는 자릿수로 반올림한 값으로 정한다."""
    rounded = round_half_up(value, 2)
    if rounded == 0:
        return EMOJI_FLAT
    return EMOJI_UP if rounded > 0 else EMOJI_DOWN


def format_day(value: dt.date) -> str:
    """날짜를 `2026-12-24 (목)`처럼 요일과 함께 적는다."""
    return f"{value:%Y-%m-%d} ({WEEKDAYS[value.weekday()]})"


def to_kst(value: dt.datetime) -> dt.datetime:
    """UTC 시각을 한국시간으로 바꾼다. 시간대가 없으면 어느 시각인지 알 수 없어 거절한다."""
    if value.tzinfo is None:
        raise ValueError("시간대가 없는 시각은 메시지에 적을 수 없습니다")
    return value.astimezone(KST)


def format_kst(value: dt.datetime) -> str:
    """UTC 시각을 한국시간 `2026-12-24 15:42`로 적는다."""
    return f"{to_kst(value):%Y-%m-%d %H:%M}"


def format_filed_at(value: dt.datetime) -> str:
    """공시의 접수 시각. 한국시간 0시 정각이면(날짜만 주는 출처) 날짜만 적는다."""
    local = to_kst(value)
    if local.time() == dt.time(0, 0):
        return f"{local:%Y-%m-%d}"
    return f"{local:%Y-%m-%d %H:%M}"


def is_http_url(value: str | None) -> bool:
    """링크로 실어도 되는 주소인지. 외부에서 받은 주소는 `http`, `https`만 싣는다."""
    return (value or "").lower().startswith(("http://", "https://"))


def table_lines(rows: list[tuple[list[str], str]], emojis: list[str] | None = None) -> list[str]:
    """표의 줄. 숫자 열은 열마다 가장 긴 값에 맞춰 오른쪽 정렬하고 이름은 맨 뒤에 둔다.

    `rows`는 (숫자 열의 글자들, 이름)이고 `emojis`가 있으면 줄 맨 앞에 붙인다.
    """
    if not rows:
        return []
    widths = [max(len(cells[i]) for cells, _ in rows) for i in range(len(rows[0][0]))]
    lines: list[str] = []
    for index, (cells, name) in enumerate(rows):
        columns = [cell.rjust(width) for cell, width in zip(cells, widths, strict=True)]
        line = "  ".join([*columns, name])
        lines.append(f"{emojis[index]} {line}" if emojis is not None else line)
    return lines


def move_lines(rows: list[MoveRow], *, table_emoji: bool) -> tuple[str, ...]:
    """급등락 표의 줄. 등락률(적는 값)이 높은 순이고, 같으면 받은 순서를 지킨다."""
    ordered = sorted(rows, key=lambda row: round_half_up(row.change_pct, 2), reverse=True)
    cells = [
        (
            [
                format_pct(row.change_pct),
                format_price(row.close, row.currency),
                format_ratio(row.volume_ratio),
            ],
            row.name,
        )
        for row in ordered
    ]
    emojis = [direction_emoji(row.change_pct) for row in ordered] if table_emoji else None
    return tuple(table_lines(cells, emojis))


# --- 메시지 ---


def disclosure_message(item: DisclosureAlert) -> Message:
    """신규 공시 알림. 서식 종류가 있으면 제목 앞에 `[10-Q]`처럼 붙인다."""
    title = f"[{item.form_type}] {item.title}" if item.form_type else item.title
    lines = (title, f"접수 {format_filed_at(item.filed_at)}")
    return Message(
        title=f"📢 공시 · {item.name} ({item.code})",
        sections=(MessageSection(lines=lines, is_table=False),),
        url=item.url if is_http_url(item.url) else None,
    )


def move_message(
    market: Market, date: dt.date, rows: list[MoveRow], *, table_emoji: bool
) -> Message:
    """급등락 알림. 시장별 한 메시지에 묶는다. `date`는 그 시장의 현지 거래일이다."""
    section = MessageSection(
        heading=MOVE_HEADING, lines=move_lines(rows, table_emoji=table_emoji), is_table=True
    )
    return Message(
        title=f"🚨 급등락 · {MARKET_LABELS[market]} {format_day(date)}", sections=(section,)
    )


def format_changed_message(adapter: str, job_label: str, cause: str) -> Message:
    """응답 형식 변경 알림. `job_label`은 작업 표의 이름(`Job.label`)이다.

    원인은 한 줄로 이어 200자까지만 싣는다. 원본 응답은 싣지 않는다.
    """
    text = " ".join(cause.split())
    if len(text) > CAUSE_MAX_CHARS:
        text = f"{text[: CAUSE_MAX_CHARS - 1]}…"
    lines = (text, FORMAT_CHANGED_NOTE) if text else (FORMAT_CHANGED_NOTE,)
    return Message(
        title=f"⚠️ 형식 변경 · {adapter} · {job_label}",
        sections=(MessageSection(lines=lines, is_table=False),),
    )


def trial_message(now: dt.datetime, *, table_emoji: bool) -> Message:
    """시험 발송. 표의 열이 맞는지 볼 수 있게 상승·하락·보합 세 줄을 넣는다(값은 가상).

    이름이 `test_`로 시작하면 테스트 파일이 가져올 때 pytest가 테스트로 모으므로 피했다.
    """
    rows = [
        MoveRow(name="상승 종목", change_pct=7.25, close=412_500, currency="KRW", volume_ratio=2.3),
        MoveRow(name="하락 종목", change_pct=-6.1, close=23_150, currency="KRW", volume_ratio=1.8),
        MoveRow(name="보합 종목", change_pct=0.0, close=1_234.5, currency="USD"),
    ]
    return Message(
        title=TEST_TITLE,
        sections=(
            MessageSection(lines=(f"보낸 시각 {format_kst(now)}",), is_table=False),
            MessageSection(
                heading=MOVE_HEADING,
                lines=move_lines(rows, table_emoji=table_emoji),
                is_table=True,
            ),
        ),
    )
