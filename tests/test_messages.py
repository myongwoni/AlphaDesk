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


# --- 시장 브리핑 (메시지 명세 2.1절) ---

DAY = dt.date(2026, 12, 24)
EOK = 100_000_000

KR_BRIEFING = """\
🇰🇷 국장 브리핑 · 2026-12-24 (목)

📊 지수
🔴 +0.82%  2,845.12  KOSPI
🔵 -0.31%    912.45  KOSDAQ

💰 수급 (억 원)
  KOSPI  KOSDAQ
 +3,210    -420  외국인
 -1,150    +180  기관
 -2,060    +240  개인

🔥 주도 섹터 (20일 · 60일 수익률)
1  +18.20%  +45.00%  조선 · 12일째
2  +12.40%  +30.10%  방산 · 🆕 신규
이탈: 2차전지

🏅 주도주 (20일 수익률)
조선: 조선A +32.00% · 조선B +25.10% · 조선C +15.30%
방산: 방산A +21.50% · 방산B +18.20% · 방산C +14.00%

⚡ 당일 강세 섹터
+6.20%  로봇
+4.10%  조선 (주도)
+3.80%  게임

🌐 거시지표
🔵 -0.31%   1,385.20  원/달러
🔴 +0.02%p      2.85  국고채 3년
🔴 +0.42%   2,650.30  금 ($)
🔵 -1.10%      71.20  WTI ($) · 12-23 기준

📅 이벤트 (7일 이내)
12-25 (금) 성탄절 휴장
12-31 (목) 연말 휴장 (국장)"""

KR_WATCH = """\
🇰🇷 국장 관심종목 · 2026-12-24 (목) · 3종목

📈 등락 (등락률 · 종가)
🔴 +7.25%  412,500  종목A
🔴 +1.42%   71,200  종목B
🔵 -0.86%  185,300  종목C

📢 신규 공시
종목A: 단일판매·공급계약체결

📰 뉴스 요약 (AI)
👍 종목A: 대형 수주 소식이 전해지며 거래가 크게 늘었다.
➖ 종목C: 3분기 실적이 시장 예상과 비슷하게 나왔다."""


def stock(name: str, return_pct: float) -> messages.LeadingStockRow:
    return messages.LeadingStockRow(name=name, return_pct=return_pct)


def leading_row(group_id: int, name: str, rank: int, **changes: object) -> messages.LeadingRow:
    values: dict[str, object] = {"status": "keep", "streak_days": 12, "returns": {20: 1.0, 60: 2.0}}
    return messages.LeadingRow(group_id=group_id, name=name, rank=rank, **{**values, **changes})


def kr_briefing(**changes: object) -> messages.Message:
    """명세 2.1절 예시의 값으로 만든 국장 브리핑. `changes`로 인자를 바꾼다."""
    values: dict[str, object] = {
        "indices": [
            messages.QuoteRow(name="KOSPI", close=2845.12, change_pct=0.82),
            messages.QuoteRow(name="KOSDAQ", close=912.45, change_pct=-0.31),
        ],
        "flows": [
            messages.FlowRow(
                name="KOSPI",
                foreign_net=3210 * EOK,
                institution_net=-1150 * EOK,
                individual_net=-2060 * EOK,
            ),
            messages.FlowRow(
                name="KOSDAQ",
                foreign_net=-420 * EOK,
                institution_net=180 * EOK,
                individual_net=240 * EOK,
            ),
        ],
        "leading": [
            leading_row(1, "조선", 1, returns={20: 18.2, 60: 45.0}),
            leading_row(2, "방산", 2, status="new", streak_days=1, returns={20: 12.4, 60: 30.1}),
        ],
        "exited": ["2차전지"],
        "leading_stocks": {
            2: [stock("방산A", 21.5), stock("방산B", 18.2), stock("방산C", 14.0)],
            1: [stock("조선A", 32.0), stock("조선B", 25.1), stock("조선C", 15.3)],
        },
        "strong": [
            messages.StrongRow(name="로봇", change_pct=6.2),
            messages.StrongRow(name="조선", change_pct=4.1, is_leading=True),
            messages.StrongRow(name="게임", change_pct=3.8),
        ],
        "macro": [
            messages.MacroRow(name="원/달러", unit="원", date=DAY, value=1385.2, change=-0.31),
            messages.MacroRow(
                name="국고채 3년", unit="%", date=DAY, value=2.85, change=0.02, in_points=True
            ),
            messages.MacroRow(name="금", unit="달러", date=DAY, value=2650.3, change=0.42),
            messages.MacroRow(
                name="WTI", unit="달러", date=dt.date(2026, 12, 23), value=71.2, change=-1.1
            ),
        ],
        "events": [
            messages.EventRow(date=dt.date(2026, 12, 25), title="성탄절 휴장"),
            messages.EventRow(date=dt.date(2026, 12, 31), title="연말 휴장", note="국장"),
        ],
        "table_emoji": True,
    }
    return messages.market_briefing_message(Market.KR, DAY, **{**values, **changes})


def headings(message: messages.Message) -> list[str | None]:
    return [section.heading for section in message.sections]


def section(message: messages.Message, start: str) -> messages.MessageSection:
    """구역 제목이 `start`로 시작하는 구역."""
    return next(s for s in message.sections if s.heading and s.heading.startswith(start))


def test_market_briefing_matches_spec_example() -> None:
    message = kr_briefing()

    # body는 AI 요약 구역을 뺀 글자다
    assert messages.plain_text(message) == KR_BRIEFING
    assert message.url is None
    # 표 구역과 글 구역. 이탈 줄은 표 다음의 구역 제목 없는 글 구역이다
    assert [(s.heading, s.is_table) for s in message.sections] == [
        ("📊 지수", True),
        ("💰 수급 (억 원)", True),
        ("🔥 주도 섹터 (20일 · 60일 수익률)", True),
        (None, False),
        ("🏅 주도주 (20일 수익률)", False),
        ("⚡ 당일 강세 섹터", True),
        ("🌐 거시지표", True),
        ("📅 이벤트 (7일 이내)", False),
    ]


def test_with_ai_summary_appends_section() -> None:
    body = kr_briefing()

    sent = messages.with_ai_summary(body, "외국인 매수가 이어지며 KOSPI가 올랐다.\n\n 둘째 줄 ")

    assert messages.plain_text(sent) == (
        f"{KR_BRIEFING}\n\n🤖 AI 요약\n외국인 매수가 이어지며 KOSPI가 올랐다.\n둘째 줄"
    )
    assert sent.sections[:-1] == body.sections
    assert sent.sections[-1].is_table is False
    # 받은 메시지는 바꾸지 않는다
    assert "🤖 AI 요약" not in headings(body)


@pytest.mark.parametrize("ai_text", [None, "", "  \n"])
def test_with_ai_summary_without_text(ai_text: str | None) -> None:
    sent = messages.with_ai_summary(kr_briefing(), ai_text)

    assert sent.sections[-1].heading == "🤖 AI 요약"
    assert sent.sections[-1].lines == ("AI 요약 없음",)


def test_market_briefing_us_has_no_flow_section() -> None:
    message = messages.market_briefing_message(
        Market.US,
        dt.date(2026, 12, 23),
        indices=[
            messages.QuoteRow(name="S&P 500", close=6012.5, change_pct=0.25),
            messages.QuoteRow(name="나스닥", close=19_876.543, change_pct=-1.2),
            messages.QuoteRow(name="다우", close=43_210.0, change_pct=0.0),
        ],
        leading=[leading_row(7, "Semiconductors", 1, streak_days=3, returns={20: 9.5, 60: 21.0})],
        # 미장 주도주의 통화와 거래대금(달러)은 메시지에 싣지 않는다
        leading_stocks={7: [stock("NVDA", 15.25), stock("AVGO", 9.1)]},
        strong=[messages.StrongRow(name="Semiconductors", change_pct=2.1, is_leading=True)],
        macro=[
            messages.MacroRow(
                name="미국 국채 10년",
                unit="%",
                date=dt.date(2026, 12, 23),
                value=4.25,
                change=-0.03,
                in_points=True,
            ),
            messages.MacroRow(
                name="VIX", unit="-", date=dt.date(2026, 12, 23), value=14.2, change=0.0
            ),
        ],
        table_emoji=True,
    )

    assert messages.plain_text(message) == (
        "🇺🇸 미장 브리핑 · 2026-12-23 (수)\n"
        "\n"
        "📊 지수\n"
        "🔴 +0.25%   6,012.50  S&P 500\n"
        "🔵 -1.20%  19,876.54  나스닥\n"
        "⚪  0.00%  43,210.00  다우\n"
        "\n"
        "🔥 주도 섹터 (20일 · 60일 수익률)\n"
        "1  +9.50%  +21.00%  Semiconductors · 3일째\n"
        "\n"
        "🏅 주도주 (20일 수익률)\n"
        "Semiconductors: NVDA +15.25% · AVGO +9.10%\n"
        "\n"
        "⚡ 당일 강세 섹터\n"
        "+2.10%  Semiconductors (주도)\n"
        "\n"
        "🌐 거시지표\n"
        "🔵 -0.03%p   4.25  미국 국채 10년\n"
        "⚪  0.00%   14.20  VIX"
    )


def test_market_briefing_drops_empty_sections() -> None:
    message = kr_briefing(flows=[], strong=[], macro=[], events=[], exited=[])

    assert headings(message) == [
        "📊 지수",
        "🔥 주도 섹터 (20일 · 60일 수익률)",
        "🏅 주도주 (20일 수익률)",
        "⚡ 당일 강세 섹터",
    ]
    # 오른 섹터가 없는 날은 구역을 빼지 않고 없다고 적는다(수집 실패와 구별한다)
    strong = section(message, "⚡")
    assert (strong.lines, strong.is_table) == (("강세 섹터 없음",), False)


def test_market_briefing_no_leading_sector() -> None:
    message = kr_briefing(leading=[], exited=[])

    leading = section(message, "🔥")
    assert leading.lines == ("주도 섹터 없음",)
    assert leading.is_table is False
    # 주도주 구역은 뺀다(자료가 넘어와도)
    assert not any((heading or "").startswith("🏅") for heading in headings(message))


def test_market_briefing_only_exited() -> None:
    message = kr_briefing(leading=[], exited=["2차전지", "바이오"], failed=["주도 섹터"])

    # 이탈이 있으면 그 날짜의 판정 값이 있는 것이라 `수집 실패`가 아니다
    assert section(message, "🔥").lines == ("주도 섹터 없음", "이탈: 2차전지, 바이오")


def test_market_briefing_skips_sector_without_stocks() -> None:
    message = kr_briefing(leading_stocks={2: [stock("방산A", 21.5)], 1: []})

    assert section(message, "🏅").lines == ("방산: 방산A +21.50%",)
    # 주도주가 하나도 없으면 구역을 뺀다
    assert "🏅 주도주 (20일 수익률)" not in headings(kr_briefing(leading_stocks=None))


def test_market_briefing_partial_failure_keeps_values() -> None:
    message = kr_briefing(failed=["수급", "테마", "수급"])

    # 제목 바로 아래의 구역 제목 없는 글 구역이다. 같은 이름은 한 번만 적는다
    assert message.sections[0] == messages.MessageSection(
        lines=("⚠️ 일부 수집 실패: 수급, 테마",), is_table=False
    )
    text = messages.plain_text(message)
    assert text.startswith(
        "🇰🇷 국장 브리핑 · 2026-12-24 (목)\n⚠️ 일부 수집 실패: 수급, 테마\n\n📊 지수\n"
    )
    # 값이 있는 구역은 그대로 싣는다
    assert "수집 실패" not in text.replace("⚠️ 일부 수집 실패", "")
    assert section(message, "💰").lines[0] == "  KOSPI  KOSDAQ"


@pytest.mark.parametrize(
    ("label", "empty", "start"),
    [
        ("지수", "indices", "📊"),
        ("수급", "flows", "💰"),
        ("주도 섹터", "leading", "🔥"),
        ("테마", "strong", "⚡"),
        ("섹터", "strong", "⚡"),
    ],
)
def test_market_briefing_failed_section_without_values(label: str, empty: str, start: str) -> None:
    message = kr_briefing(**{empty: [], "exited": [], "failed": [label]})

    failed = section(message, start)
    assert failed.lines == ("수집 실패",)
    assert failed.is_table is False
    assert message.sections[0].lines == (f"⚠️ 일부 수집 실패: {label}",)


def test_market_briefing_failed_leading_drops_stock_section() -> None:
    message = kr_briefing(leading=[], exited=[], failed=["주도 섹터"])

    assert not any((heading or "").startswith("🏅") for heading in headings(message))


def test_market_briefing_flow_single_index_and_rounding() -> None:
    flows = [
        messages.FlowRow(
            name="KOSPI",
            foreign_net=-483_650_000_000,  # -4,836.5억은 -4,837로 적는다(사사오입)
            institution_net=49_999_999,  # 0.5억 미만은 0이다
            individual_net=-40_000_000,
        )
    ]

    message = kr_briefing(flows=flows)

    assert section(message, "💰").lines == (
        "  KOSPI",
        " -4,837  외국인",
        "      0  기관",
        "      0  개인",
    )


def test_market_briefing_flow_header_follows_wide_numbers() -> None:
    flows = [
        messages.FlowRow(
            name="KOSPI", foreign_net=12_345 * EOK, institution_net=-1 * EOK, individual_net=0
        ),
        messages.FlowRow(name="KOSDAQ", foreign_net=5 * EOK, institution_net=0, individual_net=0),
    ]

    assert section(kr_briefing(flows=flows), "💰").lines == (
        "   KOSPI  KOSDAQ",
        " +12,345      +5  외국인",
        "      -1       0  기관",
        "       0       0  개인",
    )


def test_market_briefing_without_table_emoji() -> None:
    message = kr_briefing(
        indices=[
            messages.QuoteRow(name="KOSPI", close=2845.12, change_pct=0.82),
            messages.QuoteRow(name="KOSDAQ", close=912.45, change_pct=0.004),
        ],
        table_emoji=False,
    )

    # 부호만 쓴다. 보합은 부호가 없다
    assert section(message, "📊").lines == (
        "+0.82%  2,845.12  KOSPI",
        " 0.00%    912.45  KOSDAQ",
    )
    assert section(message, "🌐").lines == (
        "-0.31%   1,385.20  원/달러",
        "+0.02%p      2.85  국고채 3년",
        "+0.42%   2,650.30  금 ($)",
        "-1.10%      71.20  WTI ($) · 12-23 기준",
    )
    # 이모지가 원래 없는 표와 상태 표시는 그대로다
    assert section(message, "🔥").lines[1] == "2  +12.40%  +30.10%  방산 · 🆕 신규"


def test_market_briefing_flat_and_missing_change() -> None:
    message = kr_briefing(
        indices=[
            messages.QuoteRow(name="KOSPI", close=2845.12, change_pct=-0.004),
            messages.QuoteRow(name="KOSDAQ", close=912.45),  # 직전 봉이 없다
            messages.QuoteRow(name="없음", close=None, change_pct=1.0),  # 그 날짜의 일봉이 없다
        ],
        macro=[
            messages.MacroRow(name="VIX", unit="-", date=DAY, value=14.2),  # 직전 값이 없다
            messages.MacroRow(name="달러 인덱스", unit="-", date=DAY, value=100.0, change=0.0),
            messages.MacroRow(name="값 없음", unit="-"),
        ],
    )

    assert section(message, "📊").lines == (
        "⚪ 0.00%  2,845.12  KOSPI",
        "⚪     -    912.45  KOSDAQ",
    )
    assert section(message, "🌐").lines == (
        "⚪     -   14.20  VIX",
        "⚪ 0.00%  100.00  달러 인덱스",
    )


def test_market_briefing_long_theme_name_and_missing_return() -> None:
    name = "온디바이스 AI(인공지능) 반도체 장비·소재"
    message = kr_briefing(
        leading=[
            leading_row(1, name, 1, returns={20: 118.2}),
            leading_row(2, "방산", 10, status="new", returns={20: 2.4, 60: -3.1}),
        ],
        periods=(20, 60),
    )

    # 이름은 자르지 않고 맨 뒤에 둔다. 숫자 열만 폭을 맞춘다
    assert section(message, "🔥").lines == (
        f" 1  +118.20%       -  {name} · 12일째",
        "10    +2.40%  -3.10%  방산 · 🆕 신규",
    )


def test_market_briefing_periods_and_event_days_in_headings() -> None:
    message = kr_briefing(
        leading=[leading_row(1, "조선", 1, returns={5: 3.0, 20: 18.2, 120: 60.0})],
        periods=(5, 20, 120),
        event_days=14,
    )

    assert "🔥 주도 섹터 (5일 · 20일 · 120일 수익률)" in headings(message)
    assert "🏅 주도주 (5일 수익률)" in headings(message)
    assert "📅 이벤트 (14일 이내)" in headings(message)
    assert section(message, "🔥").lines == ("1  +3.00%  +18.20%  +60.00%  조선 · 12일째",)


# --- 관심종목 요약 (메시지 명세 2.2절) ---


def watch(name: str, change_pct: float | None, close: float | None) -> messages.QuoteRow:
    return messages.QuoteRow(name=name, close=close, change_pct=change_pct, currency="KRW")


def kr_watch(**changes: object) -> messages.Message | None:
    """명세 2.2절 예시의 값으로 만든 국장 관심종목 요약."""
    values: dict[str, object] = {
        # 등락률 순이 아니게 넘긴다
        "quotes": [watch("종목C", -0.86, 185_300), watch("종목A", 7.25, 412_500)]
        + [watch("종목B", 1.42, 71_200)],
        "disclosures": [disclosure()],
        "news": [
            messages.NewsLine(
                name="종목A",
                summary="대형 수주 소식이 전해지며 거래가 크게 늘었다.",
                sentiment="positive",
            ),
            messages.NewsLine(
                name="종목C",
                summary="3분기 실적이 시장 예상과 비슷하게 나왔다.",
                sentiment="neutral",
            ),
        ],
        "table_emoji": True,
    }
    return messages.watch_summary_message(Market.KR, DAY, **{**values, **changes})


def test_watch_summary_matches_spec_example() -> None:
    message = kr_watch()

    assert message is not None
    assert messages.plain_text(message) == KR_WATCH
    # 공시 알림과 달리 링크는 싣지 않는다
    assert message.url is None
    assert [(s.heading, s.is_table) for s in message.sections] == [
        ("📈 등락 (등락률 · 종가)", True),
        ("📢 신규 공시", False),
        ("📰 뉴스 요약 (AI)", False),
    ]


def test_watch_summary_us_with_earnings() -> None:
    message = messages.watch_summary_message(
        Market.US,
        dt.date(2026, 12, 23),
        quotes=[
            messages.QuoteRow(name="종목E", close=340.0, change_pct=-2.5, currency="USD"),
            messages.QuoteRow(name="ETF F", close=1_234.565, change_pct=0.5, currency="USD"),
        ],
        earnings=[
            messages.EventRow(date=dt.date(2027, 1, 28), title="종목E", note="장 마감 뒤"),
            messages.EventRow(date=dt.date(2027, 1, 29), title="종목G"),
        ],
        disclosures=[disclosure(name="종목E", title="Quarterly report", form_type="10-Q")],
        news=[
            messages.NewsLine(name="종목E", summary="실적이 예상을 밑돌았다.", sentiment="negative")
        ],
        table_emoji=True,
    )

    assert message is not None
    assert messages.plain_text(message) == (
        "🇺🇸 미장 관심종목 · 2026-12-23 (수) · 2종목\n"
        "\n"
        "📈 등락 (등락률 · 종가)\n"
        "🔴 +0.50%  1,234.57  ETF F\n"
        "🔵 -2.50%    340.00  종목E\n"
        "\n"
        "📅 실적 발표 (7일 이내)\n"
        "01-28 (목) 종목E (장 마감 뒤)\n"
        "01-29 (금) 종목G\n"
        "\n"
        "📢 신규 공시\n"
        "종목E: [10-Q] Quarterly report\n"
        "\n"
        "📰 뉴스 요약 (AI)\n"
        "👎 종목E: 실적이 예상을 밑돌았다."
    )


def test_watch_summary_drops_empty_sections() -> None:
    message = kr_watch(disclosures=[], news=[])

    assert message is not None
    # AI가 실패해 요약이 없으면 뉴스 요약 구역을 뺀다
    assert headings(message) == ["📈 등락 (등락률 · 종가)"]


def test_watch_summary_none_without_watchlist() -> None:
    assert kr_watch(quotes=[]) is None


def test_watch_summary_counts_only_rows_with_bar() -> None:
    quotes = [
        watch("일봉 없음", None, None),
        watch("첫 봉", None, 1_000),  # 직전 봉이 없어 등락률을 내지 못한다
        watch("보합", 0.004, 2_000),
        watch("먼저", -1.0, 3_000),
        watch("나중", -1.004, 4_000),
    ]

    message = kr_watch(quotes=quotes)

    assert message is not None
    assert message.title == "🇰🇷 국장 관심종목 · 2026-12-24 (목) · 4종목"
    # 등락률(적는 값)이 높은 순, 같으면 받은 순서, 등락률이 없으면 맨 뒤다
    assert message.sections[0].lines == (
        "⚪  0.00%  2,000  보합",
        "🔵 -1.00%  3,000  먼저",
        "🔵 -1.00%  4,000  나중",
        "⚪      -  1,000  첫 봉",
    )


def test_watch_summary_without_table_emoji() -> None:
    message = kr_watch(table_emoji=False)

    assert message is not None
    assert message.sections[0].lines == (
        "+7.25%  412,500  종목A",
        "+1.42%   71,200  종목B",
        "-0.86%  185,300  종목C",
    )


def test_watch_summary_failed_quotes() -> None:
    partial = kr_watch(failed=["등락"])
    assert partial is not None
    assert partial.sections[0].lines == ("⚠️ 일부 수집 실패: 등락",)
    assert partial.sections[1].lines[0] == "🔴 +7.25%  412,500  종목A"

    # 그 날짜의 일봉이 하나도 없으면 구역에 `수집 실패`만 적는다
    empty = kr_watch(quotes=[watch("종목A", None, None)], failed=["등락"], disclosures=[], news=[])
    assert empty is not None
    assert messages.plain_text(empty) == (
        "🇰🇷 국장 관심종목 · 2026-12-24 (목) · 0종목\n"
        "⚠️ 일부 수집 실패: 등락\n"
        "\n"
        "📈 등락 (등락률 · 종가)\n"
        "수집 실패"
    )


def test_watch_summary_unknown_sentiment_rejected() -> None:
    news = [messages.NewsLine(name="종목A", summary="문장", sentiment="great")]

    with pytest.raises(ValueError, match="great"):
        kr_watch(news=news)


# --- 서식 없는 글자 ---


def test_plain_text_has_no_markup() -> None:
    message = messages.with_ai_summary(kr_briefing(failed=["수급"]), "문장")

    text = messages.plain_text(message)

    for mark in ("<b>", "<pre>", "**", "```", "&amp;"):
        assert mark not in text
    # 제목, 구역 제목, 줄이 순서대로 들어 있다
    assert text.splitlines()[0] == message.title
    for item in message.sections:
        assert "\n".join([*([item.heading] if item.heading else []), *item.lines]) in text


def test_plain_text_keeps_special_chars_and_skips_url() -> None:
    message = messages.disclosure_message(disclosure(title="A&B <합병> *결정*"))

    assert messages.plain_text(message) == (
        "📢 공시 · 종목A (000000)\nA&B <합병> *결정*\n접수 2026-12-24 15:42"
    )


def test_plain_text_skips_empty_section() -> None:
    message = messages.Message(
        title="제목",
        sections=(
            messages.MessageSection(lines=(), is_table=False),
            messages.MessageSection(heading="구역", lines=(), is_table=True),
        ),
    )

    assert messages.plain_text(message) == "제목\n\n구역"


def test_format_eok_matches_web() -> None:
    for value in (0, 49_999_999, 50_000_000, -50_000_000, 321_000_000_000, -483_650_000_000):
        assert messages.format_eok(value) == web.format_eok(value)


@pytest.mark.parametrize("value", [1385.2, 2.845, 2.855, 0.0, -0.004, 19_876.543])
def test_format_number_matches_web_macro_value(value: float) -> None:
    assert messages.format_number(value) == web.format_macro_value(value)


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
