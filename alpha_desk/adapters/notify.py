"""알림 채널의 공용 서식·분할·발송. 메시지 명세(DG05) 1.4절과 어댑터 명세(DG01) 6.1절을 따른다.

채널마다 다른 것은 `Markup`으로 받고, `Message`를 "보낼 조각의 목록"으로 바꾼다.
어댑터는 조각을 `send_chunks`에 넘겨 보내기만 한다.
"""

import logging
import math
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import httpx

from alpha_desk.domain import Message, MessageSection, TemporaryError

logger = logging.getLogger(__name__)

RATE_LIMITED = 429
MAX_RESENDS = 2  # 조각 하나를 다시 보내는 횟수
DEFAULT_WAIT_SECONDS = 1.0  # 응답이 기다릴 시간을 알려 주지 않았을 때
MAX_WAIT_SECONDS = 30.0  # 이보다 길게 기다리라고 하면 기다리지 않고 실패로 본다

ELLIPSIS = "…"
_ZWJ = "\u200d"  # 이모지 여러 개를 하나로 잇는 글자
_JOINING_CATEGORIES = ("Mn", "Me", "Cf")  # 앞 글자에 붙는 글자(변형 선택자, 결합 기호, ZWJ)


@dataclass(frozen=True, kw_only=True, slots=True)
class Markup:
    """채널마다 다른 서식. `bold`와 `block`은 특수문자를 이미 바꾼 글을 받는다."""

    bold: Callable[[str], str]  # 제목을 굵게
    block: Callable[[str], str]  # 표의 줄들(줄바꿈으로 이은 글)을 고정폭 블록으로
    escape_text: Callable[[str], str]  # 제목, 구역 제목, 글 구역의 특수문자 바꾸기
    escape_table: Callable[[str], str]  # 표 구역의 줄(블록 안)의 특수문자 바꾸기
    escape_url: Callable[[str], str]  # 링크 주소. 글처럼 바꾸면 주소가 깨지는 채널이 있다
    limit: int  # 조각 하나의 기준 글자 수(UTF-16 단위)


# 조각에 들어갈 덩어리: (서식을 입힌 글, 제목 바로 뒤에 올 때의 구분, 다른 덩어리 뒤에 올 때의 구분)
type _Piece = tuple[str, str, str]

_LINE = "\n"
_BLANK = "\n\n"


def units(text: str) -> int:
    """UTF-16 단위로 센 글자 수. 한글은 1, BMP 밖의 이모지는 2다."""
    return len(text.encode("utf-16-le")) // 2


def render(message: Message, markup: Markup) -> list[str]:
    """메시지를 보낼 조각의 목록으로 바꾼다. 모든 조각은 `markup.limit` 이하다.

    기준 이하면 조각 하나이고 순서 표시가 없다. 넘으면 구역 경계에서 나누고(구역 하나가
    넘으면 줄 단위로) 모든 조각을 `제목 (1/2)`로 시작한다. 링크는 마지막 조각 끝에 둔다.
    """
    whole = _join(_title(message.title, markup), _pieces(message, markup, None))
    if units(whole) <= markup.limit:
        return [whole]
    # 순서 표시의 자릿수에 따라 본문에 쓸 자리가 달라진다. 자릿수가 모자라면 늘려 다시 나눈다
    digits = 1
    while True:
        widest = "9" * digits
        # 제목이 기준의 절반을 넘으면 잘라 본문 자리를 남긴다
        title = _clip(
            message.title,
            lambda text, widest=widest: _title(f"{text} ({widest}/{widest})", markup),
            markup.limit // 2,
        )
        room = markup.limit - units(_title(f"{title} ({widest}/{widest})", markup))
        groups = _pack(_pieces(message, markup, room - len(_BLANK)), room)
        if len(groups) < 10**digits:
            break
        digits += 1
    total = len(groups)
    if total == 1:
        # 제목이나 링크를 잘라 한 조각에 들어간 경우다. 순서 표시를 붙이지 않는다
        return [_join(_title(title, markup), groups[0])]
    return [
        _join(_title(f"{title} ({index}/{total})", markup), group)
        for index, group in enumerate(groups, start=1)
    ]


def send_chunks(
    adapter: str,
    operation: str,
    chunks: Sequence[str],
    post: Callable[[str], httpx.Response],
    retry_after: Callable[[httpx.Response], float | None],
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """조각을 차례로 보낸다. HTTP 429면 응답이 알려 준 시간만큼 기다린 뒤 다시 보낸다.

    `post`는 조각 하나를 한 번 보내고 응답을 돌려준다. 429가 아닌 실패는 `post`가 판정해
    어댑터 오류를 낸다. `retry_after`는 429 응답에서 기다릴 시간(초)을 읽고 없으면 `None`이다.
    다시 보내기는 조각마다 2회까지다. 조각 하나라도 실패하면 예외를 내고 남은 조각은 보내지
    않는다. 응답 원문은 오류에 담지 않는다(비밀값을 가리는 일은 어댑터의 몫이다).
    """
    for index, chunk in enumerate(chunks, start=1):
        position = f"조각 {index}/{len(chunks)}"
        for resends_left in range(MAX_RESENDS, -1, -1):
            response = post(chunk)
            if response.status_code != RATE_LIMITED:
                break
            wait = retry_after(response)
            if wait is None or math.isnan(wait):
                wait = DEFAULT_WAIT_SECONDS
            wait = max(wait, 0.0)
            # 무한대도 여기서 걸린다(기다리지 않는다)
            if wait > MAX_WAIT_SECONDS:
                raise TemporaryError(
                    adapter,
                    operation,
                    f"HTTP 429: {wait:.0f}초 뒤에 다시 보내라는 응답이라 기다리지 않음({position})",
                )
            if resends_left == 0:
                raise TemporaryError(
                    adapter,
                    operation,
                    f"HTTP 429: {MAX_RESENDS}회 다시 보낸 뒤에도 한도 초과({position})",
                )
            logger.warning(
                "%s %s: 한도 초과, %.1f초 뒤 다시 보냄(%s)", adapter, operation, wait, position
            )
            sleep(wait)


def header_retry_after(response: httpx.Response) -> float | None:
    """`Retry-After` 헤더가 알려 준 기다릴 시간(초). 없거나 숫자가 아니면 `None`이다."""
    try:
        return float(response.headers.get("Retry-After", ""))
    except ValueError:
        return None


def _title(title: str, markup: Markup) -> str:
    return markup.bold(markup.escape_text(title))


def _join(head: str, pieces: Sequence[_Piece]) -> str:
    parts = [head]
    for index, (text, lead, gap) in enumerate(pieces):
        parts += [lead if index == 0 else gap, text]
    return "".join(parts)


def _section_text(heading: str | None, lines: Sequence[str], is_table: bool, markup: Markup) -> str:
    """구역 하나(또는 그 일부)에 서식을 입힌다. 표는 `heading`을 블록 밖에 둔다."""
    escape = markup.escape_table if is_table else markup.escape_text
    body = _LINE.join(escape(line) for line in lines)
    if is_table and lines:
        body = markup.block(body)
    parts = [] if heading is None else [markup.escape_text(heading)]
    if lines:
        parts.append(body)
    return _LINE.join(parts)


def _section_piece(
    heading: str | None, lines: Sequence[str], is_table: bool, markup: Markup
) -> _Piece:
    # 제목 바로 뒤의 `heading` 없는 글은 빈 줄 없이 붙인다(DG05 3.1절·3.3절의 예시)
    lead = _BLANK if is_table or heading is not None else _LINE
    return (_section_text(heading, lines, is_table, markup), lead, _BLANK)


def _pieces(message: Message, markup: Markup, budget: int | None) -> list[_Piece]:
    """구역과 링크를 덩어리로 바꾼다. `budget`이 있으면 그보다 큰 구역을 줄 단위로 나눈다."""
    pieces: list[_Piece] = []
    for section in message.sections:
        if section.heading is None and not section.lines:
            continue
        piece = _section_piece(section.heading, section.lines, section.is_table, markup)
        if budget is None or units(piece[0]) <= budget:
            pieces.append(piece)
        else:
            pieces += _split_section(section, markup, budget)
    if message.url:
        url = message.url
        if budget is not None:
            # 기준보다 긴 주소는 어차피 보낼 수 없다. 조각이 기준을 넘지 않게만 한다
            url = _clip(url, markup.escape_url, budget)
        pieces.append((markup.escape_url(url), _LINE, _LINE))
    return pieces


def _split_section(section: MessageSection, markup: Markup, budget: int) -> list[_Piece]:
    """기준을 넘는 구역을 줄 단위로 나눈다. `heading`은 첫 덩어리에만 둔다."""
    is_table = section.is_table
    heading = section.heading
    if heading is not None:
        heading = _clip(heading, markup.escape_text, budget // 2)
    pieces: list[_Piece] = []
    lines: list[str] = []
    for line in section.lines:
        if units(_section_text(heading, [*lines, line], is_table, markup)) <= budget:
            lines.append(line)
            continue
        if lines:
            pieces.append(_section_piece(heading, lines, is_table, markup))
            heading = None
        # 새 덩어리의 첫 줄이다. 혼자서도 기준을 넘으면 자른다
        line = _clip(
            line,
            lambda text, heading=heading: _section_text(heading, [text], is_table, markup),
            budget,
        )
        lines = [line]
    if lines or heading is not None:
        pieces.append(_section_piece(heading, lines, is_table, markup))
    return pieces


def _pack(pieces: Sequence[_Piece], room: int) -> list[list[_Piece]]:
    """덩어리를 순서대로 조각에 채운다. `room`은 제목을 뺀 조각 하나의 자리다."""
    groups: list[list[_Piece]] = [[]]
    used = 0
    for piece in pieces:
        text, lead, gap = piece
        cost = units(text) + len(gap if groups[-1] else lead)
        if groups[-1] and used + cost > room:
            groups.append([])
            used = 0
            cost = units(text) + len(lead)
        groups[-1].append(piece)
        used += cost
    return groups


def _clip(raw: str, fmt: Callable[[str], str], budget: int) -> str:
    """`fmt(raw)`가 `budget` 이하가 되도록 `raw`의 뒤를 자르고 `…`를 붙인다. 맞으면 그대로다.

    서식을 입히기 전의 글을 자르므로 바꿔 쓴 특수문자(`&amp;` 등)가 중간에 끊기지 않는다.
    """
    if units(fmt(raw)) <= budget:
        return raw
    low, high = 0, len(raw) - 1  # 남길 글자 수의 범위
    while low < high:
        middle = (low + high + 1) // 2
        if units(fmt(raw[:middle] + ELLIPSIS)) <= budget:
            low = middle
        else:
            high = middle - 1
    while low > 0 and _inside_emoji(raw, low):
        low -= 1
    return raw[:low] + ELLIPSIS


def _inside_emoji(text: str, index: int) -> bool:
    """`text[index]` 앞에서 자르면 글자 여러 개로 된 이모지 하나가 반으로 잘리는지."""
    following, previous = text[index], text[index - 1]
    if previous == _ZWJ or unicodedata.category(following) in _JOINING_CATEGORIES:
        return True
    if _is_skin_tone(following):
        return True
    if not (_is_flag_letter(following) and _is_flag_letter(previous)):
        return False
    # 국기는 글자 두 개가 한 쌍이다. 앞에 이어진 국기 글자가 홀수면 쌍의 가운데다
    count = 0
    while count < index and _is_flag_letter(text[index - 1 - count]):
        count += 1
    return count % 2 == 1


def _is_skin_tone(char: str) -> bool:
    return 0x1F3FB <= ord(char) <= 0x1F3FF


def _is_flag_letter(char: str) -> bool:
    return 0x1F1E6 <= ord(char) <= 0x1F1FF
