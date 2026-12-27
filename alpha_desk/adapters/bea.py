"""미국 경제분석국(BEA) 어댑터(GDP·개인소비지출 발표일). 어댑터 명세(DG01) 6.1절을 따른다."""

import datetime as dt
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import httpx

from alpha_desk.adapters.http import HttpCaller
from alpha_desk.adapters.releases import Release, own_releases, release_events
from alpha_desk.config import Config
from alpha_desk.domain import Event, FormatChangedError

RELEASE_DATES_URL = "https://apps.bea.gov/API/signup/release_dates.json"
USER_AGENT = "data-collector/0.1"  # 키도 연락처도 필요 없는 공개 파일이다
MIN_INTERVAL = 1.0  # 호출 간격(초). 한 번의 수집에서 한 번만 받는다


class BeaAdapter:
    """미국 GDP와 개인소득·지출의 발표 예정일."""

    name = "bea"

    def __init__(
        self,
        config: Config,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        releases: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        self._caller = HttpCaller(self.name, MIN_INTERVAL, transport=transport, sleep=sleep)
        self._now = now  # 시각에 따라 달라지는 동작이 없다. 다른 어댑터와 생성자 모양만 맞춘다
        self._releases = own_releases(self.name, releases)

    def set_releases(self, releases: Sequence[Mapping[str, Any]]) -> None:
        """받을 발표를 바꾼다. 설정 `event.releases`를 그대로 넘기면 자기 몫만 고른다."""
        self._releases = own_releases(self.name, releases)

    def available(self) -> bool:
        return True

    def check(self) -> None:
        """발표일 파일을 한 번 받아 설정된 발표의 형식을 확인한다."""
        self._times("check")

    def events(self, start: dt.date, end: dt.date, symbols: list[str] | None = None) -> list[Event]:
        """설정된 발표의 예정일. 파일을 한 번 받는다."""
        if not self._releases or start > end:
            return []
        return release_events(self._times("events"), start, end)

    def _times(self, operation: str) -> list[tuple[Release, dt.datetime]]:
        """설정된 발표의 시각(UTC). 이름이 파일에 없으면 형식 변경이다."""
        response = self._caller.request(
            operation, "GET", RELEASE_DATES_URL, headers={"User-Agent": USER_AGENT}
        )
        if response.status_code != 200:
            cause = f"예상하지 못한 응답(HTTP {response.status_code})"
            raise self._format_changed(operation, cause, response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise self._format_changed(operation, "응답이 JSON이 아닙니다", response) from exc
        if not isinstance(payload, dict):
            raise self._format_changed(operation, "응답이 JSON 객체가 아닙니다", response)
        times: list[tuple[Release, dt.datetime]] = []
        for release in self._releases:
            entry = payload.get(release.source_code)
            stamps = entry.get("release_dates") if isinstance(entry, dict) else None
            if not isinstance(stamps, list):
                cause = f"파일에 {release.source_code!r}의 발표일이 없습니다"
                raise self._format_changed(operation, cause, response)
            for stamp in stamps:
                try:
                    when = dt.datetime.fromisoformat(stamp)
                except (TypeError, ValueError) as exc:
                    cause = f"{release.source_code!r}의 시각을 읽을 수 없습니다: {stamp!r}"
                    raise self._format_changed(operation, cause, response) from exc
                if when.tzinfo is None:
                    cause = f"{release.source_code!r}의 시각에 시간대가 없습니다: {stamp!r}"
                    raise self._format_changed(operation, cause, response)
                times.append((release, when))
        return times

    def _format_changed(
        self, operation: str, cause: str, response: httpx.Response
    ) -> FormatChangedError:
        return FormatChangedError(self.name, operation, cause, self._caller.sanitize(response.text))
