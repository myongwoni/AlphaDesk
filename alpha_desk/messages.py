"""알림 메시지 조립. 값을 받아 `Message`를 만드는 순수 함수만 둔다. 메시지 명세(DG05) 1~3절.

DB와 어댑터를 모른다. 채널별 서식과 분할은 `adapters/notify.py`가 한다.
"""

import datetime as dt
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from alpha_desk.domain import LeadingStatus, Market, Message, MessageSection, Sentiment

KST = ZoneInfo("Asia/Seoul")
WEEKDAYS = "월화수목금토일"
MARKET_LABELS = {Market.KR: "국장", Market.US: "미장"}
MARKET_FLAGS = {Market.KR: "🇰🇷", Market.US: "🇺🇸"}
EMOJI_UP, EMOJI_DOWN, EMOJI_FLAT = "🔴", "🔵", "⚪"
SENTIMENT_EMOJI = {Sentiment.POSITIVE: "👍", Sentiment.NEGATIVE: "👎", Sentiment.NEUTRAL: "➖"}
WON_PER_EOK = 100_000_000
MACRO_UNIT_MARKS = {"달러": "$"}  # 거시지표 이름 뒤에 `금 ($)`처럼 붙이는 단위
# 일부 수집 실패 줄에 적는 구역 이름. 브리핑 흐름이 수집 이력의 실패 대상을 이것으로 바꿔 넘긴다
FAILED_INDEX, FAILED_FLOW, FAILED_LEADING = "지수", "수급", "주도 섹터"
FAILED_THEME, FAILED_SECTOR, FAILED_QUOTE = "테마", "섹터", "등락"
FAILED_TEXT = "수집 실패"
NO_LEADING_TEXT = "주도 섹터 없음"
NO_STRONG_TEXT = "강세 섹터 없음"
NO_AI_TEXT = "AI 요약 없음"
AI_HEADING = "🤖 AI 요약"
FLOW_INDENT = " "  # 수급 표의 줄 앞에 두는 한 칸(DG05 2.1절의 예시와 같은 글자)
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


@dataclass(frozen=True, kw_only=True, slots=True)
class QuoteRow:
    """지수 표와 관심종목 등락 표의 한 줄. `close`가 없으면(그 날짜의 일봉 없음) 표에서 뺀다."""

    name: str
    close: float | None
    change_pct: float | None = None  # 직전 봉이 없으면 `-`로 적는다
    currency: str | None = None  # 지수는 비운다(통화와 관계없이 소수 둘째 자리)


@dataclass(frozen=True, kw_only=True, slots=True)
class FlowRow:
    """수급 표의 한 열. 시장 하나의 하루 순매수(원)다."""

    name: str  # 머리글 줄에 적는 지수 이름(`KOSPI`)
    foreign_net: int
    institution_net: int
    individual_net: int


@dataclass(frozen=True, kw_only=True, slots=True)
class LeadingRow:
    """주도 섹터 한 줄. `queries.LeadingSector`와 항목 이름이 같다."""

    group_id: int
    name: str
    rank: int
    status: str  # `LeadingStatus`의 `new`·`keep`
    streak_days: int
    returns: Mapping[int, float]  # 기간(거래일)별 수익률(%)


@dataclass(frozen=True, kw_only=True, slots=True)
class LeadingStockRow:
    """주도주 하나. 거래대금은 메시지에 싣지 않는다."""

    name: str
    return_pct: float


@dataclass(frozen=True, kw_only=True, slots=True)
class StrongRow:
    """당일 강세 섹터 한 줄. `leading.StrongSector`와 항목 이름이 같다."""

    name: str
    change_pct: float
    is_leading: bool = False


@dataclass(frozen=True, kw_only=True, slots=True)
class MacroRow:
    """거시지표 한 줄. `change`는 `in_points`가 참이면 차이(%p), 거짓이면 등락률(%)이다."""

    name: str
    unit: str
    date: dt.date | None = None  # 값의 날짜. 브리핑 날짜와 다르면 `· 12-23 기준`을 붙인다
    value: float | None = None  # 없으면 줄을 뺀다
    change: float | None = None
    in_points: bool = False


@dataclass(frozen=True, kw_only=True, slots=True)
class EventRow:
    """이벤트 한 줄. 실적 발표에서는 `title`이 종목 이름, `note`가 발표 시점이다."""

    date: dt.date
    title: str
    note: str | None = None


@dataclass(frozen=True, kw_only=True, slots=True)
class NewsLine:
    """종목 하나의 뉴스 요약."""

    name: str
    summary: str
    sentiment: str  # `Sentiment`의 값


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


def format_number(value: float) -> str:
    """지수와 거시지표의 값. 쉼표를 넣고 소수 둘째 자리까지 쓴다(`web.format_macro_value`)."""
    return f"{round_half_up(value, 2):,.2f}"


def format_eok(value: int) -> str:
    """원화 금액을 부호를 붙인 억 단위 정수로 쓴다(`web.format_eok`). 0은 부호 없이 쓴다."""
    eok = int((Decimal(value) / WON_PER_EOK).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return "0" if eok == 0 else f"{eok:+,}"


def format_day(value: dt.date) -> str:
    """날짜를 `2026-12-24 (목)`처럼 요일과 함께 적는다."""
    return f"{value:%Y-%m-%d} ({WEEKDAYS[value.weekday()]})"


def format_short_day(value: dt.date) -> str:
    """이벤트의 날짜를 `12-25 (금)`처럼 적는다."""
    return f"{value:%m-%d} ({WEEKDAYS[value.weekday()]})"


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


def disclosure_title(item: DisclosureAlert) -> str:
    """공시 제목. 서식 종류가 있으면 앞에 `[10-Q]`처럼 붙인다."""
    return f"[{item.form_type}] {item.title}" if item.form_type else item.title


def _pct_cell(value: float | None) -> str:
    return "-" if value is None else format_pct(value)


def _emoji(value: float | None) -> str:
    return EMOJI_FLAT if value is None else direction_emoji(value)


def quote_lines(rows: Sequence[QuoteRow], *, table_emoji: bool) -> list[str]:
    """지수·등락 표의 줄(등락률, 종가, 이름). 받은 순서를 지키고 종가가 없는 줄은 뺀다."""
    shown = [(row, row.close) for row in rows if row.close is not None]
    cells = [
        (
            [
                _pct_cell(row.change_pct),
                format_number(close) if row.currency is None else format_price(close, row.currency),
            ],
            row.name,
        )
        for row, close in shown
    ]
    emojis = [_emoji(row.change_pct) for row, _ in shown] if table_emoji else None
    return table_lines(cells, emojis)


def flow_lines(flows: Sequence[FlowRow]) -> list[str]:
    """수급 표의 줄. 머리글 줄(지수 이름)과 외국인·기관·개인 세 줄이다. 방향 이모지는 없다."""
    if not flows:
        return []
    rows = [
        ([flow.name for flow in flows], ""),
        ([format_eok(flow.foreign_net) for flow in flows], "외국인"),
        ([format_eok(flow.institution_net) for flow in flows], "기관"),
        ([format_eok(flow.individual_net) for flow in flows], "개인"),
    ]
    # 머리글도 한 줄로 넣어 숫자 열과 같은 폭으로 오른쪽 정렬한다. 이름이 없어 남는 끝 공백은 뗀다
    return [f"{FLOW_INDENT}{line}".rstrip() for line in table_lines(rows)]


def leading_lines(rows: Sequence[LeadingRow], periods: Sequence[int]) -> list[str]:
    """주도 섹터 표의 줄. `순위  20일  60일  이름 · 12일째`이고 신규는 `🆕 신규`다."""
    cells = [
        (
            [str(row.rank), *(_pct_cell(row.returns.get(days)) for days in periods)],
            f"{row.name} · "
            + ("🆕 신규" if row.status == LeadingStatus.NEW else f"{row.streak_days}일째"),
        )
        for row in rows
    ]
    return table_lines(cells)


def macro_lines(rows: Sequence[MacroRow], day: dt.date, *, table_emoji: bool) -> list[str]:
    """거시지표 표의 줄(변화, 값, 이름). 값이 없는 지표는 뺀다.

    `%p`와 `%`가 섞이면 `%`끼리 세로로 맞도록 `%` 쪽에 한 칸을 둔다.
    """
    shown = [(row, row.value) for row in rows if row.value is not None]
    pad = " " if any(row.in_points for row, _ in shown) else ""
    cells = []
    for row, value in shown:
        change = _pct_cell(row.change) + ("p" if row.in_points and row.change is not None else pad)
        name = row.name
        if row.unit in MACRO_UNIT_MARKS:
            name += f" ({MACRO_UNIT_MARKS[row.unit]})"
        if row.date is not None and row.date != day:
            name += f" · {row.date:%m-%d} 기준"
        cells.append(([change, format_number(value)], name))
    emojis = [_emoji(row.change) for row, _ in shown] if table_emoji else None
    return table_lines(cells, emojis)


def event_lines(rows: Sequence[EventRow]) -> tuple[str, ...]:
    """이벤트·실적 발표의 줄. `12-25 (금) 제목 (메모)`이고 받은 순서를 지킨다."""
    return tuple(
        f"{format_short_day(row.date)} {row.title}" + (f" ({row.note})" if row.note else "")
        for row in rows
    )


def _section(
    heading: str, lines: Sequence[str], *, is_table: bool, failed: bool = False
) -> list[MessageSection]:
    """구역 하나. 줄이 없으면 구역을 빼고, 그 구역의 수집이 실패했으면 `수집 실패`를 적는다."""
    if lines:
        return [MessageSection(heading=heading, lines=tuple(lines), is_table=is_table)]
    if failed:
        return [MessageSection(heading=heading, lines=(FAILED_TEXT,), is_table=False)]
    return []


def _failed_section(failed: Sequence[str]) -> list[MessageSection]:
    """제목 아래의 `⚠️ 일부 수집 실패: 수급, 테마` 한 줄. 같은 이름은 한 번만 적는다."""
    if not failed:
        return []
    names = ", ".join(dict.fromkeys(failed))
    return [MessageSection(lines=(f"⚠️ 일부 수집 실패: {names}",), is_table=False)]


# --- 메시지 ---


def disclosure_message(item: DisclosureAlert) -> Message:
    """신규 공시 알림. 서식 종류가 있으면 제목 앞에 `[10-Q]`처럼 붙인다."""
    lines = (disclosure_title(item), f"접수 {format_filed_at(item.filed_at)}")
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


def market_briefing_message(
    market: Market,
    day: dt.date,
    *,
    indices: Sequence[QuoteRow],
    flows: Sequence[FlowRow] = (),
    leading: Sequence[LeadingRow] = (),
    exited: Sequence[str] = (),
    leading_stocks: Mapping[int, Sequence[LeadingStockRow]] | None = None,
    strong: Sequence[StrongRow] = (),
    macro: Sequence[MacroRow] = (),
    events: Sequence[EventRow] = (),
    periods: Sequence[int] = (20, 60),
    event_days: int = 7,
    failed: Sequence[str] = (),
    table_emoji: bool,
) -> Message:
    """시장 브리핑의 수치 본문(AI 요약 구역 없음). 메시지 명세 2.1절.

    이것의 `plain_text`가 `market_briefing.body`이고, 보낼 메시지는 `with_ai_summary`로 만든다.
    `day`는 브리핑 날짜, `leading`은 순위순, `leading_stocks`는 그룹 id별 주도주(순위순),
    `periods`는 `leading.periods`, `event_days`는 `event.briefing_days`다. `failed`는 수집이
    실패한 구역의 이름(`FAILED_*`)이고, 그 구역에 값이 하나도 없으면 구역 안에 `수집 실패`를 적는다.
    """
    sections = _failed_section(failed)
    sections += _section(
        "📊 지수",
        quote_lines(indices, table_emoji=table_emoji),
        is_table=True,
        failed=FAILED_INDEX in failed,
    )
    sections += _section(
        "💰 수급 (억 원)", flow_lines(flows), is_table=True, failed=FAILED_FLOW in failed
    )

    spans = " · ".join(f"{days}일" for days in periods)
    leading_heading = f"🔥 주도 섹터 ({spans} 수익률)"
    exit_lines = (f"이탈: {', '.join(exited)}",) if exited else ()
    if leading:
        sections += _section(leading_heading, leading_lines(leading, periods), is_table=True)
        # 이탈은 표 다음의 글 줄이다(고정폭 블록 밖)
        if exit_lines:
            sections.append(MessageSection(lines=exit_lines, is_table=False))
        stocks = leading_stocks or {}
        stock_lines = [
            f"{row.name}: "
            + " · ".join(f"{s.name} {format_pct(s.return_pct)}" for s in stocks[row.group_id])
            for row in leading
            if stocks.get(row.group_id)
        ]
        sections += _section(f"🏅 주도주 ({periods[0]}일 수익률)", stock_lines, is_table=False)
    else:
        # 이탈만 있는 날도 그 날짜의 판정 값이 있는 것이라 `수집 실패`가 아니다
        missing = FAILED_TEXT if FAILED_LEADING in failed and not exited else NO_LEADING_TEXT
        sections += _section(leading_heading, (missing, *exit_lines), is_table=False)

    strong_rows = [
        ([format_pct(row.change_pct)], f"{row.name} (주도)" if row.is_leading else row.name)
        for row in strong
    ]
    strong_heading = "⚡ 당일 강세 섹터"
    if strong_rows:
        sections += _section(strong_heading, table_lines(strong_rows), is_table=True)
    else:
        # 오른 섹터가 없는 날도 구역을 둔다. 수집이 실패한 날과 구별해 적는다
        strong_failed = FAILED_THEME in failed or FAILED_SECTOR in failed
        missing = FAILED_TEXT if strong_failed else NO_STRONG_TEXT
        sections += _section(strong_heading, (missing,), is_table=False)
    sections += _section(
        "🌐 거시지표", macro_lines(macro, day, table_emoji=table_emoji), is_table=True
    )
    sections += _section(f"📅 이벤트 ({event_days}일 이내)", event_lines(events), is_table=False)
    return Message(
        title=f"{MARKET_FLAGS[market]} {MARKET_LABELS[market]} 브리핑 · {format_day(day)}",
        sections=tuple(sections),
    )


def with_ai_summary(message: Message, ai_text: str | None) -> Message:
    """시장 브리핑의 끝에 AI 요약 구역을 붙인다. 문장이 없으면 `AI 요약 없음`을 적는다."""
    lines = tuple(line.strip() for line in (ai_text or "").splitlines() if line.strip())
    section = MessageSection(heading=AI_HEADING, lines=lines or (NO_AI_TEXT,), is_table=False)
    return replace(message, sections=(*message.sections, section))


def watch_summary_message(
    market: Market,
    day: dt.date,
    *,
    quotes: Sequence[QuoteRow],
    earnings: Sequence[EventRow] = (),
    disclosures: Sequence[DisclosureAlert] = (),
    news: Sequence[NewsLine] = (),
    event_days: int = 7,
    failed: Sequence[str] = (),
    table_emoji: bool,
) -> Message | None:
    """관심종목 요약. 메시지 명세 2.2절. 관심종목이 없으면(`quotes`가 비면) `None`이다.

    `quotes`는 그 시장의 관심종목 전체이고, 그 날짜의 일봉이 없는 종목은 `close`를 비워 넘긴다.
    등락 표는 등락률(적는 값)이 높은 순이고 같으면 받은 순서, 등락률이 없으면 맨 뒤다.
    `earnings`(미장만)·`disclosures`(접수순)·`news`는 받은 순서대로 적고 비면 구역을 뺀다.
    """
    if not quotes:
        return None
    ordered = sorted(
        (row for row in quotes if row.close is not None),
        key=lambda row: (
            row.change_pct is not None,
            round_half_up(row.change_pct or 0.0, 2),
        ),
        reverse=True,
    )
    sections = _failed_section(failed)
    sections += _section(
        "📈 등락 (등락률 · 종가)",
        quote_lines(ordered, table_emoji=table_emoji),
        is_table=True,
        failed=FAILED_QUOTE in failed,
    )
    sections += _section(
        f"📅 실적 발표 ({event_days}일 이내)", event_lines(earnings), is_table=False
    )
    sections += _section(
        "📢 신규 공시",
        [f"{item.name}: {disclosure_title(item)}" for item in disclosures],
        is_table=False,
    )
    sections += _section(
        "📰 뉴스 요약 (AI)",
        [
            f"{SENTIMENT_EMOJI[Sentiment(item.sentiment)]} {item.name}: {item.summary}"
            for item in news
        ],
        is_table=False,
    )
    label = MARKET_LABELS[market]
    return Message(
        title=f"{MARKET_FLAGS[market]} {label} 관심종목 · {format_day(day)} · {len(ordered)}종목",
        sections=tuple(sections),
    )


def plain_text(message: Message) -> str:
    """메시지의 서식 없는 글자(제목, 구역 제목, 줄). 링크는 싣지 않는다.

    구역 사이는 빈 줄이고, 구역 제목이 없는 구역은 앞 구역(또는 제목)에 바로 붙인다.
    """
    parts = [message.title]
    for section in message.sections:
        lines = [*([] if section.heading is None else [section.heading]), *section.lines]
        if lines:
            parts += ["\n" if section.heading is None else "\n\n", "\n".join(lines)]
    return "".join(parts)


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
