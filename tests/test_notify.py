import html
import logging

import httpx
import pytest

from alpha_desk.adapters import notify
from alpha_desk.adapters.notify import Markup, render, send_chunks, units
from alpha_desk.domain import Message, MessageSection, TemporaryError


def _html(limit: int = 4000) -> Markup:
    """텔레그램 모양의 서식."""

    def escape(text: str) -> str:
        return html.escape(text, quote=False)

    return Markup(
        bold=lambda text: f"<b>{text}</b>",
        block=lambda text: f"<pre>{text}</pre>",
        escape_text=escape,
        escape_table=escape,
        escape_url=escape,
        limit=limit,
    )


def _markdown(limit: int = 1900) -> Markup:
    """디스코드 모양의 서식."""
    return Markup(
        bold=lambda text: f"**{text}**",
        block=lambda text: f"```\n{text}\n```",
        escape_text=lambda text: text.replace("*", "\\*").replace("_", "\\_"),
        escape_table=lambda text: text.replace("`", "'"),
        escape_url=lambda text: text,
        limit=limit,
    )


def _text(*lines: str, heading: str | None = None) -> MessageSection:
    return MessageSection(heading=heading, lines=lines, is_table=False)


def _table(*lines: str, heading: str | None = None) -> MessageSection:
    return MessageSection(heading=heading, lines=lines, is_table=True)


def _assert_within(chunks: list[str], limit: int) -> None:
    assert all(units(chunk) <= limit for chunk in chunks), [units(chunk) for chunk in chunks]


# --- 글자 수 ---


def test_units_counts_utf16() -> None:
    assert units("abc") == 3
    assert units("한글") == 2
    assert units("🔴") == 2  # BMP 밖의 글자는 2다
    assert units("⚠️") == 2  # 글자와 변형 선택자
    assert units("🇰🇷") == 4


# --- 배치 ---


def test_render_short_text_message_is_one_chunk_without_number() -> None:
    message = Message(
        title="📢 공시 · 종목A (000000)",
        sections=(_text("단일판매·공급계약체결 <정정> & 기타", "접수 2026-12-24 15:42"),),
        url="https://example.com/view?a=1&b=2",
    )
    assert render(message, _html()) == [
        "<b>📢 공시 · 종목A (000000)</b>\n"
        "단일판매·공급계약체결 &lt;정정&gt; &amp; 기타\n"
        "접수 2026-12-24 15:42\n"
        "https://example.com/view?a=1&amp;b=2"
    ]


def test_render_table_puts_heading_outside_block_after_blank_line() -> None:
    message = Message(
        title="🚨 급등락 · 국장 2026-12-24 (목)",
        sections=(
            _table(
                "🔴 +7.25%  412,500  x2.3  종목A",
                "🔵 -6.10%   23,150  x1.8  종목`D",
                heading="(등락률 · 종가 · 20일 평균 대비 거래량)",
            ),
        ),
    )
    assert render(message, _markdown()) == [
        "**🚨 급등락 · 국장 2026-12-24 (목)**\n\n"
        "(등락률 · 종가 · 20일 평균 대비 거래량)\n"
        "```\n🔴 +7.25%  412,500  x2.3  종목A\n🔵 -6.10%   23,150  x1.8  종목'D\n```"
    ]


def test_render_separates_sections_with_blank_line_and_escapes_by_kind() -> None:
    message = Message(
        title="🧪 시험 *제목*",
        sections=(
            _text("보낸 시각 a_b"),
            _table("+1.00%  a_b"),
            _text("글 줄", heading="📰 뉴스 요약"),
        ),
        url="https://example.com/a_b",
    )
    assert render(message, _markdown()) == [
        "**🧪 시험 \\*제목\\***\n"
        "보낸 시각 a\\_b\n\n"
        "```\n+1.00%  a_b\n```\n\n"
        "📰 뉴스 요약\n글 줄\n"
        "https://example.com/a_b"  # 주소는 글처럼 바꾸지 않는다
    ]


def test_render_skips_empty_section_and_handles_title_only() -> None:
    message = Message(title="제목", sections=(_text(), _table(heading="머리글만")))
    assert render(message, _html()) == ["<b>제목</b>\n\n머리글만"]
    assert render(Message(title="제목", sections=()), _html()) == ["<b>제목</b>"]


# --- 분할 ---


def test_render_splits_at_section_boundary_with_numbers_and_link_at_end() -> None:
    sections = tuple(
        _text(*[f"{name} 줄 {index}" for index in range(5)], heading=f"구역 {name}")
        for name in "가나다라"
    )
    message = Message(title="📊 제목", sections=sections, url="https://example.com/x")
    markup = _html(limit=130)
    chunks = render(message, markup)
    assert len(chunks) > 1
    _assert_within(chunks, markup.limit)
    total = len(chunks)
    for index, chunk in enumerate(chunks, start=1):
        assert chunk.startswith(f"<b>📊 제목 ({index}/{total})</b>\n\n구역 ")
    # 구역이 통째로 한 조각에 들어 있고 순서가 그대로다
    body = "\n\n".join(chunk.split("\n\n", 1)[1] for chunk in chunks)
    expected = "\n\n".join(
        "\n".join([f"구역 {name}", *[f"{name} 줄 {index}" for index in range(5)]])
        for name in "가나다라"
    )
    assert body == expected + "\nhttps://example.com/x"
    assert chunks[-1].endswith("\nhttps://example.com/x")
    assert all("https://" not in chunk for chunk in chunks[:-1])


def test_render_splits_long_table_by_lines_and_wraps_each_block() -> None:
    lines = [f"🔴 +{index}.00%  {index:>7,}  종목{index}" for index in range(40)]
    message = Message(
        title="🚨 급등락",
        sections=(_text("앞 글"), _table(*lines, heading="(머리글)"), _text("뒤 글")),
    )
    markup = _markdown(limit=300)
    chunks = render(message, markup)
    assert len(chunks) > 2
    _assert_within(chunks, markup.limit)
    assert sum(chunk.count("(머리글)") for chunk in chunks) == 1  # 첫 덩어리에만
    seen: list[str] = []
    for chunk in chunks:
        assert chunk.count("```") % 2 == 0  # 블록이 조각마다 닫혀 있다
        blocks = chunk.split("```")[1::2]
        seen += [line for block in blocks for line in block.strip("\n").split("\n")]
    assert seen == lines  # 줄이 빠지거나 겹치지 않는다
    assert chunks[0].startswith(f"**🚨 급등락 (1/{len(chunks)})**\n앞 글")
    assert chunks[-1].endswith("\n\n뒤 글")


def test_render_splits_long_text_section_by_lines() -> None:
    lines = [f"문장 {index} " + "가" * 30 for index in range(10)]
    message = Message(title="제목", sections=(_text(*lines, heading="📰 뉴스"),))
    markup = _html(limit=120)
    chunks = render(message, markup)
    _assert_within(chunks, markup.limit)
    assert chunks[0].startswith(f"<b>제목 (1/{len(chunks)})</b>\n\n📰 뉴스\n문장 0")
    # 이어지는 조각은 구역 제목 없이 제목 바로 뒤에 붙는다
    assert chunks[1].startswith(f"<b>제목 (2/{len(chunks)})</b>\n문장 ")
    body = "\n".join(chunk.split("</b>", 1)[1].strip("\n") for chunk in chunks)
    assert body == "\n".join(["📰 뉴스", *lines])


def test_render_cuts_too_long_line_with_ellipsis() -> None:
    message = Message(title="제목", sections=(_text("가&" * 200, "짧은 줄"),))
    markup = _html(limit=100)
    chunks = render(message, markup)
    _assert_within(chunks, markup.limit)
    cut = chunks[0].split("\n", 1)[1]
    assert cut.endswith("…") and cut.startswith("가&amp;가&amp;")
    assert "&amp;" not in cut.replace("&amp;", "") and "&" not in cut.replace("&amp;", "")
    assert chunks[-1].endswith("짧은 줄")
    # 기준에 거의 꽉 차게 자른다
    assert units(chunks[0]) > markup.limit - len("&amp;") - 1


def test_render_cut_does_not_split_emoji() -> None:
    for emoji in ("🔴", "🇰🇷", "👨‍👩‍👧", "⚠️", "👍🏽"):
        for limit in range(60, 75):
            markup = _html(limit=limit)
            chunks = render(Message(title="제목", sections=(_table(emoji * 60),)), markup)
            _assert_within(chunks, limit)
            assert len(chunks) == 1 or all("…" not in chunk for chunk in chunks[1:])
            kept = chunks[0].split("<pre>", 1)[1].removesuffix("…</pre>")
            assert kept and kept == emoji * (len(kept) // len(emoji)), (emoji, limit)
            kept.encode("utf-16-le").decode("utf-16-le")  # 반쪽짜리 글자가 없다


def test_render_counts_korean_and_emoji_in_utf16_units() -> None:
    # 줄 하나가 이모지 20개(40단위)다. 글자 수(코드포인트)로 세면 기준을 넘는 조각이 생긴다
    lines = ["🔴" * 20 for _ in range(30)]
    message = Message(title="한글 제목 🇰🇷", sections=(_table(*lines),))
    markup = _html(limit=200)
    chunks = render(message, markup)
    _assert_within(chunks, markup.limit)
    assert any(len(chunk) <= markup.limit // 2 for chunk in chunks)
    assert sum(chunk.count("🔴") for chunk in chunks) == 600


def test_render_keeps_every_chunk_within_limit_for_many_shapes() -> None:
    sections = (
        _text("짧은 글 <1>"),
        _table(*[f"+{index}.25%  1,234,567  x1.2  종목{index} & <b>" for index in range(120)]),
        _text(*["긴 문장 " * 40] * 3, heading="📰 *뉴스*_요약_"),
        _table("🔵" * 700, heading="(아주 긴 줄)"),
    )
    message = Message(
        title="🇰🇷 국장 브리핑 2026-12-24 (목)", sections=sections, url="https://x.y/z"
    )
    for markup in (_html(), _markdown(), _html(limit=150), _markdown(limit=97)):
        chunks = render(message, markup)
        assert len(chunks) > 1
        _assert_within(chunks, markup.limit)
        total = len(chunks)
        for index, chunk in enumerate(chunks, start=1):
            assert f"({index}/{total})" in chunk.split("\n", 1)[0]
        assert chunks[-1].endswith("https://x.y/z")


def test_render_numbers_with_two_digits_stay_within_limit() -> None:
    lines = [f"줄 {index:03d} " + "나" * 40 for index in range(60)]
    markup = _html(limit=80)
    chunks = render(Message(title="제목", sections=(_text(*lines),)), markup)
    assert len(chunks) >= 10
    _assert_within(chunks, markup.limit)
    assert chunks[9].startswith(f"<b>제목 (10/{len(chunks)})</b>")


def test_render_cuts_too_long_title_when_splitting() -> None:
    markup = _html(limit=100)
    lines = ["본문 " * 10] * 6
    chunks = render(Message(title="긴제목" * 100, sections=(_text(*lines),)), markup)
    assert len(chunks) > 1
    _assert_within(chunks, markup.limit)
    assert all(chunk.startswith("<b>긴제목") and "… (" in chunk for chunk in chunks)


def test_render_single_chunk_after_cutting_has_no_number() -> None:
    # 제목과 긴 줄을 자르고 나니 한 조각에 들어간 경우다. `(1/1)`을 붙이지 않는다
    markup = _html(limit=100)
    chunks = render(Message(title="긴제목" * 100, sections=(_text("본문 " * 60),)), markup)
    assert len(chunks) == 1
    _assert_within(chunks, markup.limit)
    assert chunks[0].startswith("<b>긴제목") and "…</b>" in chunks[0]
    assert "(1/1)" not in chunks[0]


# --- 발송 ---


class FakeChannel:
    """가짜 채널. 정해 둔 응답을 차례로 주고, 다 쓰면 200을 준다."""

    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.posted: list[str] = []
        self.sleeps: list[float] = []

    def post(self, chunk: str) -> httpx.Response:
        self.posted.append(chunk)
        return self.responses.pop(0) if self.responses else httpx.Response(200)

    def send(self, chunks: list[str]) -> None:
        send_chunks("telegram", "send", chunks, self.post, _retry_after, sleep=self.sleeps.append)


def _retry_after(response: httpx.Response) -> float | None:
    return response.json().get("retry_after")


def _limited(retry_after: float | None = None) -> httpx.Response:
    return httpx.Response(429, json={} if retry_after is None else {"retry_after": retry_after})


def test_send_chunks_sends_in_order_without_waiting() -> None:
    channel = FakeChannel()
    channel.send(["하나", "둘", "셋"])
    assert channel.posted == ["하나", "둘", "셋"]
    assert channel.sleeps == []


def test_send_chunks_waits_and_resends_after_429(caplog: pytest.LogCaptureFixture) -> None:
    channel = FakeChannel(httpx.Response(200), _limited(2.5), _limited())
    with caplog.at_level(logging.WARNING, logger="alpha_desk.adapters.notify"):
        channel.send(["하나", "둘", "셋"])
    assert channel.posted == ["하나", "둘", "둘", "둘", "셋"]
    assert channel.sleeps == [2.5, notify.DEFAULT_WAIT_SECONDS]  # 알려 준 시간이 없으면 1초
    assert "한도 초과" in caplog.text and "둘" not in caplog.text  # 본문은 로그에 없다


def test_send_chunks_gives_up_after_two_resends_and_stops() -> None:
    channel = FakeChannel(_limited(1), _limited(1), _limited(1))
    with pytest.raises(TemporaryError) as caught:
        channel.send(["하나", "둘"])
    assert channel.posted == ["하나"] * 3  # 처음 1회와 다시 보내기 2회. 남은 조각은 보내지 않는다
    assert channel.sleeps == [1, 1]
    assert caught.value.adapter == "telegram" and caught.value.operation == "send"
    assert "조각 1/2" in caught.value.cause and "하나" not in str(caught.value)


def test_send_chunks_resend_count_is_per_chunk() -> None:
    channel = FakeChannel(_limited(1), _limited(1), httpx.Response(200), _limited(1), _limited(1))
    channel.send(["하나", "둘"])
    assert channel.posted == ["하나"] * 3 + ["둘"] * 3
    assert channel.sleeps == [1, 1, 1, 1]


def test_send_chunks_does_not_wait_longer_than_30_seconds() -> None:
    channel = FakeChannel(_limited(30))
    channel.send(["하나"])
    assert channel.sleeps == [30]  # 30초까지는 기다린다
    channel = FakeChannel(_limited(30.5))
    with pytest.raises(TemporaryError, match="기다리지 않음"):
        channel.send(["하나", "둘"])
    assert channel.posted == ["하나"] and channel.sleeps == []


def test_send_chunks_infinite_retry_after_does_not_wait() -> None:
    # 본문의 `Infinity`나 헤더의 `inf`를 읽은 경우다
    channel = FakeChannel(_limited())
    with pytest.raises(TemporaryError, match="기다리지 않음"):
        send_chunks(
            "telegram",
            "send",
            ["하나", "둘"],
            channel.post,
            lambda _response: float("inf"),
            sleep=channel.sleeps.append,
        )
    assert channel.posted == ["하나"] and channel.sleeps == []


def test_send_chunks_nan_retry_after_waits_default() -> None:
    channel = FakeChannel(_limited())
    send_chunks(
        "telegram",
        "send",
        ["하나"],
        channel.post,
        lambda _response: float("nan"),
        sleep=channel.sleeps.append,
    )
    assert channel.posted == ["하나", "하나"]
    assert channel.sleeps == [notify.DEFAULT_WAIT_SECONDS]


def test_send_chunks_stops_when_post_raises() -> None:
    posted: list[str] = []

    def post(chunk: str) -> httpx.Response:
        posted.append(chunk)
        if chunk == "둘":
            raise TemporaryError("discord", "send", "네트워크 오류")
        return httpx.Response(200)

    with pytest.raises(TemporaryError, match="네트워크 오류"):
        send_chunks("discord", "send", ["하나", "둘", "셋"], post, _retry_after)
    assert posted == ["하나", "둘"]
