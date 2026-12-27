"""미국 노동통계국(BLS) 어댑터(소비자물가·고용 발표일). 어댑터 명세(DG01) 6.1절을 따른다.

연간 일정 화면과 구독용 달력 파일을 함께 읽는다. 화면이 기준이고 달력 파일은 화면을 받지
못한 해에만 쓴다.
"""

import datetime as dt
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from html.parser import HTMLParser
from typing import Any

import httpx

from alpha_desk.adapters.http import HttpCaller
from alpha_desk.adapters.releases import EASTERN, Release, own_releases, release_events
from alpha_desk.config import Config
from alpha_desk.domain import AdapterError, AuthError, Event, FormatChangedError, TemporaryError

logger = logging.getLogger(__name__)

SCHEDULE_URL = "https://www.bls.gov/schedule/{year}/home.htm"
CALENDAR_URL = "https://www.bls.gov/schedule/news_release/bls.ics"
USER_AGENT = "data-collector/0.1 (contact: {email})"
MIN_INTERVAL = 3.0  # 호출 간격(초). 화면과 달력 파일에 함께 적용한다
# 월간 발표가 연간 화면 하나에 실리는 최대 건수. 발표가 취소된 해는 더 적다(2025년은 11건)
MAX_RELEASES_PER_YEAR = 12
RATE_LIMITED = 429
NOT_FOUND = 404  # 아직 공개되지 않은 해의 화면

_SCHEDULE_TABLE = "release-list"
_SCREEN_DATE = "%A, %B %d, %Y"  # `Friday, January 08, 2027`
_SCREEN_TIME = "%I:%M %p"  # `08:30 AM`. 화면의 시각과 달력 파일의 `US-Eastern`은 미국 동부시간이다
_CALENDAR_START = "DTSTART;TZID=US-Eastern"
_CALENDAR_TIME = re.compile(r"\d{8}T\d{6}")  # `20260113T083000`


def _squash(text: str) -> str:
    """공백을 정리한다. 화면은 줄바꿈과 `&nbsp;`가 섞여 온다."""
    return " ".join(text.split())


class _ScheduleParser(HTMLParser):
    """달별 표(`table.release-list`)의 행을 (날짜, 시각, 이름)으로 뽑는다."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables = 0
        self.rows: list[tuple[str, str, str]] = []
        self._in_table = False
        self._row: dict[str, str] | None = None
        self._cell: str | None = None
        self._in_strong = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = (dict(attrs).get("class") or "").split()
        if tag == "table":
            self._in_table = _SCHEDULE_TABLE in classes
            self.tables += self._in_table
        elif self._in_table and tag == "tr":
            self._row = {"date": "", "time": "", "name": ""}
        elif self._row is not None and tag == "td":
            cells = [name.removesuffix("-cell") for name in classes if name.endswith("-cell")]
            self._cell = cells[0] if cells else None
        elif self._row is not None and tag == "strong":
            self._in_strong = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "table":
            self._in_table = False
        elif tag == "td":
            self._cell = None
        elif tag == "strong":
            self._in_strong = False
        elif tag == "tr" and self._row is not None:
            row = self._row
            self._row = None
            if row["date"].strip():  # 머리글 행에는 날짜 칸이 없다
                self.rows.append((_squash(row["date"]), _squash(row["time"]), _squash(row["name"])))

    def handle_data(self, data: str) -> None:
        if self._row is None:
            return
        if self._cell in ("date", "time"):
            self._row[self._cell] += data
        elif self._cell == "desc" and self._in_strong:
            # 이름은 `<strong>` 안에만 있다. 뒤의 ` for December 2026`은 읽지 않는다
            self._row["name"] += data


class BlsAdapter:
    """미국 소비자물가·고용 보고서의 발표 예정일."""

    name = "bls"

    def __init__(
        self,
        config: Config,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        releases: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        self._email = config.user_email
        email = self._email or ""
        # 연락처는 모든 요청의 헤더에 들어간다. 소문자로 바뀌어 되돌아오는 경우도 가린다
        secrets = [email, email.lower()]
        self._caller = HttpCaller(
            self.name,
            MIN_INTERVAL,
            secrets=secrets,
            # 자동 요청을 차단하는 곳이라 429를 다시 부르지 않는다. 403은 공용 호출부가 원래
            # 다시 부르지 않고 그대로 돌려준다
            no_retry_statuses=(RATE_LIMITED,),
            transport=transport,
            sleep=sleep,
        )
        self._now = now  # 시각에 따라 달라지는 동작이 없다. 다른 어댑터와 생성자 모양만 맞춘다
        self._releases = own_releases(self.name, releases)

    def set_releases(self, releases: Sequence[Mapping[str, Any]]) -> None:
        """받을 발표를 바꾼다. 설정 `event.releases`를 그대로 넘기면 자기 몫만 고른다."""
        self._releases = own_releases(self.name, releases)

    def available(self) -> bool:
        return bool(self._email)

    def check(self) -> None:
        """달력 파일을 한 번 받아 형식을 확인한다(화면보다 가벼운 요청이다)."""
        operation = "check"
        self._calendar_times(operation, self._fetch(operation, CALENDAR_URL))

    def events(self, start: dt.date, end: dt.date, symbols: list[str] | None = None) -> list[Event]:
        """설정된 발표의 예정일. 화면을 받은 해는 화면만, 받지 못한 해는 달력 파일만 쓴다.

        화면을 받지 못한 해의 일정이 달력 파일에도 없으면 오류를 낸다(빈 목록으로 넘기면 일정이
        없는 것처럼 보인다). 화면이 404인 해는 아직 공개되지 않은 것으로 보고 비워 둔다.
        """
        operation = "events"
        self._user_agent(operation)
        if not self._releases or start > end:
            return []
        years = range(start.year, end.year + 1)
        screens: dict[int, list[tuple[Release, dt.datetime]]] = {}
        unpublished: list[int] = []  # 화면이 404인 해
        failed: dict[int, AdapterError] = {}  # 화면을 받지 못한 해와 그 까닭
        for year in years:
            try:
                page = self._fetch_screen(operation, year)
            except FormatChangedError as exc:
                # 그 해의 화면만 이상한 경우다. 다른 해는 계속 받는다
                self._warn_screen(operation, year, exc, "달력 파일만 씁니다")
                failed[year] = exc
                continue
            except AdapterError as exc:
                # 차단(403·429)과 장애는 다른 해도 같을 것이라 화면을 더 요청하지 않는다
                self._warn_screen(
                    operation, year, exc, "남은 화면은 요청하지 않고 달력 파일만 씁니다"
                )
                failed.update({later: exc for later in years if later >= year})
                break
            if page is None:
                unpublished.append(year)
            else:
                screens[year] = self._screen_times(operation, year, page)
        try:
            calendar = self._calendar_times(operation, self._fetch(operation, CALENDAR_URL))
        except AdapterError as exc:
            if not screens:
                raise
            logger.warning(
                "%s %s: 달력 파일을 받지 못했습니다(%s). 화면만 씁니다",
                self.name,
                operation,
                exc.cause,
            )
            calendar = []
        calendar_years = {when.year for _release, when in calendar}
        lost = [year for year in failed if year not in calendar_years]
        if lost:
            # 조용히 넘기면 그 해의 일정이 빈 채로 수집이 성공한 것처럼 보인다
            exc = failed[lost[0]]
            names = ", ".join(f"{year}년" for year in lost)
            cause = f"{names} 일정을 받지 못했습니다. 화면: {exc.cause}. 달력 파일에도 없습니다"
            raise type(exc)(self.name, operation, cause, exc.raw_response) from exc
        for year in unpublished:
            if year in calendar_years:
                logger.warning(
                    "%s %s: %d년 일정 화면을 받지 못했습니다(HTTP %d). 달력 파일만 씁니다",
                    self.name,
                    operation,
                    year,
                    NOT_FOUND,
                )
            else:
                logger.info(
                    "%s %s: %d년 일정이 아직 공개되지 않았습니다(화면 HTTP %d, 달력 파일에 없음)",
                    self.name,
                    operation,
                    year,
                    NOT_FOUND,
                )
        times = [item for found in screens.values() for item in found]
        # 화면을 받은 해는 화면이 기준이다. 달력 파일의 그 해 날짜는 버린다
        times += [(release, when) for release, when in calendar if when.year not in screens]
        return release_events(times, start, end)

    def _warn_screen(self, operation: str, year: int, exc: AdapterError, action: str) -> None:
        logger.warning(
            "%s %s: %d년 일정 화면을 받지 못했습니다(%s). %s",
            self.name,
            operation,
            year,
            exc.cause,
            action,
        )

    # --- 읽기 ---

    def _screen_times(
        self, operation: str, year: int, page: str
    ) -> list[tuple[Release, dt.datetime]]:
        """연간 화면에서 설정된 발표의 시각(미국 동부시간). 시각이 빈 행(휴일)은 버린다."""
        parser = _ScheduleParser()
        parser.feed(page)
        parser.close()
        if not parser.tables:
            raise self._format_changed(operation, f"{year}년 화면에 일정 표가 없습니다", page)
        by_name = {release.source_code: release for release in self._releases}
        times: list[tuple[Release, dt.datetime]] = []
        for day_text, time_text, name in parser.rows:
            release = by_name.get(name)  # 글자 전체가 같은 이름만 고른다
            if release is None or not time_text:
                continue
            try:
                day = dt.datetime.strptime(day_text, _SCREEN_DATE).date()
                clock = dt.datetime.strptime(time_text, _SCREEN_TIME).time()
            except ValueError as exc:
                cause = f"{year}년 화면의 날짜·시각 형식이 다릅니다: {day_text!r} {time_text!r}"
                raise self._format_changed(operation, cause, page) from exc
            times.append((release, dt.datetime.combine(day, clock, EASTERN)))
        for release in self._releases:
            count = sum(1 for found, _when in times if found is release)
            if not 1 <= count <= MAX_RELEASES_PER_YEAR:
                cause = (
                    f"{year}년 화면의 {release.source_code!r}가 "
                    f"1~{MAX_RELEASES_PER_YEAR}건이 아닙니다({count}건)"
                )
                raise self._format_changed(operation, cause, page)
        return times

    def _calendar_times(self, operation: str, text: str) -> list[tuple[Release, dt.datetime]]:
        """달력 파일에서 설정된 발표의 시각. 줄은 접혀 있지 않다."""
        by_name = {release.source_code: release for release in self._releases}
        times: list[tuple[Release, dt.datetime]] = []
        entries = 0
        entry: dict[str, str] | None = None
        for line in text.splitlines():
            if line == "BEGIN:VEVENT":
                entry = {}
            elif line == "END:VEVENT" and entry is not None:
                entries += 1
                release = by_name.get(_squash(entry.get("SUMMARY", "")))
                if release is not None:
                    stamp = entry.get(_CALENDAR_START, "")
                    if not _CALENDAR_TIME.fullmatch(stamp):
                        cause = f"달력 파일의 {release.source_code!r}에 시작 시각이 없습니다"
                        raise self._format_changed(operation, cause, text)
                    try:
                        when = dt.datetime.strptime(stamp, "%Y%m%dT%H%M%S")
                    except ValueError as exc:
                        cause = f"달력 파일의 시작 시각을 읽을 수 없습니다: {stamp!r}"
                        raise self._format_changed(operation, cause, text) from exc
                    times.append((release, when.replace(tzinfo=EASTERN)))
                entry = None
            elif entry is not None and ":" in line:
                field, value = line.split(":", 1)
                entry[field] = value
        if not entries:
            raise self._format_changed(operation, "달력 파일에 일정이 없습니다", text)
        return times

    # --- 호출 ---

    def _user_agent(self, operation: str) -> str:
        if not self._email:
            raise AuthError(self.name, operation, "연락처(USER_EMAIL)가 설정되지 않았습니다")
        if not (self._email.isascii() and self._email.isprintable()):
            # 헤더에 실을 수 없는 글자다. 값은 비밀이라 문구에 적지 않는다
            raise AuthError(
                self.name, operation, "연락처(USER_EMAIL)에 영문·숫자·기호만 쓸 수 있습니다"
            )
        return USER_AGENT.format(email=self._email)

    def _fetch_screen(self, operation: str, year: int) -> str | None:
        """연간 화면을 한 번 받는다. 화면이 없으면(404) `None`이다."""
        response = self._request(operation, SCHEDULE_URL.format(year=year))
        return None if response.status_code == NOT_FOUND else self._body(operation, response)

    def _fetch(self, operation: str, url: str) -> str:
        """화면이나 달력 파일을 한 번 받는다."""
        return self._body(operation, self._request(operation, url))

    def _request(self, operation: str, url: str) -> httpx.Response:
        """한 번 부른다. 403과 429는 다시 부르지 않는다."""
        headers = {"User-Agent": self._user_agent(operation)}
        return self._caller.request(operation, "GET", url, headers=headers)

    def _body(self, operation: str, response: httpx.Response) -> str:
        """응답의 본문. 200이 아니면 오류로 바꾼다."""
        if response.status_code == 200:
            return response.text
        raw = self._caller.sanitize(response.text)
        if response.status_code == RATE_LIMITED:
            raise TemporaryError(
                self.name, operation, "호출 한도 초과(HTTP 429). 다시 부르지 않습니다", raw
            )
        if response.status_code == 403:
            # 연락처를 밝히지 않았거나 차단된 요청이다(본문에 자동 수집 금지 안내가 온다)
            raise AuthError(self.name, operation, "요청이 거절되었습니다(HTTP 403)", raw)
        raise FormatChangedError(
            self.name, operation, f"예상하지 못한 응답(HTTP {response.status_code})", raw
        )

    def _format_changed(self, operation: str, cause: str, text: str) -> FormatChangedError:
        return FormatChangedError(self.name, operation, cause, self._caller.sanitize(text))
