"""기능별 인터페이스. 어댑터 명세(DG01) 1절·3절을 따른다. 모든 메서드는 동기 호출이다."""

import datetime as dt
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from alpha_desk.domain import (
    Company,
    DailyBar,
    Disclosure,
    Event,
    FinancialItem,
    InvestorFlow,
    MacroPoint,
    Market,
    Message,
    NewsItem,
    SectorGroupKind,
    SectorGroupRef,
    SectorSnapshot,
    SymbolKind,
)


class Adapter(Protocol):
    """모든 어댑터의 공통 기능."""

    name: str

    def available(self) -> bool:
        """필요한 키가 설정되어 있는지."""
        ...

    def check(self) -> None:
        """실제 API를 한 번 호출해 형식을 확인한다. 문제가 있으면 `AdapterError`를 낸다."""
        ...


class DailyBarSource(Protocol):
    def daily_bars(
        self, market: Market, kind: SymbolKind, code: str, start: dt.date, end: dt.date
    ) -> list[DailyBar]: ...


class InvestorFlowSource(Protocol):
    def investor_flows(self, code: str, start: dt.date, end: dt.date) -> list[InvestorFlow]: ...

    def market_flow(self, index_code: str, day: dt.date) -> InvestorFlow:
        """그 지수 시장 전체의 `day` 하루 순매수(원). `index_code`는 제공자의 지수 코드다.

        응답에 날짜가 없고 휴장일에는 전 거래일 값이 오므로, 부르는 쪽이 지수의 일봉이 있는 날짜만
        요청한다.
        """
        ...


class SectorSource(Protocol):
    def sector_groups(self, group_kind: SectorGroupKind) -> list[SectorGroupRef]: ...

    def sector_snapshot(
        self, group_code: str, days: int, *, members: bool = True
    ) -> SectorSnapshot | None:
        """그룹의 `days`일 수익률. `members`가 거짓이면 첫 쪽만 불러 구성 종목을 비운다.

        값이 빈 그룹이면 `None`이다.
        """
        ...


class DisclosureSource(Protocol):
    def disclosures(self, corp_id: str, since: dt.datetime) -> list[Disclosure]: ...


class FinancialSource(Protocol):
    def financials(self, corp_id: str, start_year: int) -> list[FinancialItem]: ...


class CompanySource(Protocol):
    def company(self, market: Market, code: str) -> Company | None: ...


class NewsSource(Protocol):
    def news(self, query: str, since: dt.datetime) -> list[NewsItem]: ...


class MacroSource(Protocol):
    def macro_points(self, code: str, start: dt.date, end: dt.date) -> list[MacroPoint]: ...


class EventSource(Protocol):
    def events(
        self, start: dt.date, end: dt.date, symbols: list[str] | None = None
    ) -> list[Event]: ...


class ReleaseSource(EventSource, Protocol):
    """지표 발표일을 주는 어댑터(`bls`, `bea`, `fred`). 받을 발표는 수집기가 넘긴다."""

    def set_releases(self, releases: Sequence[Mapping[str, Any]]) -> None:
        """설정 `event.releases`를 그대로 받는다. 어댑터는 `adapter`가 자기 이름인 발표만 쓴다."""
        ...


class TextWriter(Protocol):
    model: str  # 쓴 모델 이름. 요약과 함께 저장한다

    def write(
        self, prompt: str, *, system: str | None = None, schema: Mapping[str, Any] | None = None
    ) -> str:
        """문장을 돌려준다. `schema`를 주면 그 모양의 JSON 글자다.

        스키마의 길이 제한은 강제되지 않으므로 글자 수는 부르는 쪽이 검증한다.
        """
        ...


class Notifier(Protocol):
    def send(self, message: Message) -> None: ...
