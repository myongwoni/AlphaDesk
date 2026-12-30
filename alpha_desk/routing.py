"""어댑터 등록 표와 연결 설정. 어댑터 명세(DG01) 5절을 따른다."""

import logging
from collections.abc import Callable
from typing import cast

from sqlalchemy.orm import Session

from alpha_desk import settings
from alpha_desk.adapters.bea import BeaAdapter
from alpha_desk.adapters.bls import BlsAdapter
from alpha_desk.adapters.dart import DartAdapter
from alpha_desk.adapters.discord import DiscordAdapter
from alpha_desk.adapters.ecos import EcosAdapter
from alpha_desk.adapters.edgar import EdgarAdapter
from alpha_desk.adapters.finnhub import FinnhubAdapter
from alpha_desk.adapters.fred import FredAdapter
from alpha_desk.adapters.gemini import GeminiAdapter
from alpha_desk.adapters.goldapi import GoldApiAdapter
from alpha_desk.adapters.kiwoom import KiwoomAdapter
from alpha_desk.adapters.naver import NaverAdapter
from alpha_desk.adapters.telegram import TelegramAdapter
from alpha_desk.adapters.yahoo import YahooAdapter
from alpha_desk.config import Config
from alpha_desk.domain import DataKind, Market, SymbolKind
from alpha_desk.ports import Adapter, TextWriter

logger = logging.getLogger(__name__)

# 어댑터를 만드는 함수(보통 어댑터 클래스). 어댑터를 추가할 때 여기에 한 줄을 더한다
ADAPTER_FACTORIES: list[Callable[[Config], Adapter]] = [
    KiwoomAdapter,
    YahooAdapter,
    DartAdapter,
    EdgarAdapter,
    EcosAdapter,
    FredAdapter,
    GoldApiAdapter,
    BlsAdapter,
    BeaAdapter,
    NaverAdapter,
    FinnhubAdapter,
    GeminiAdapter,
    TelegramAdapter,
    DiscordAdapter,
]

# 알림 채널의 어댑터 이름. 이 순서로 보낸다
NOTIFIER_NAMES: tuple[str, ...] = ("telegram", "discord")
# 문장을 쓰는 어댑터 이름. 하나뿐이고 다른 어댑터로 넘어가지 않는다
TEXT_WRITER_NAME = "gemini"

_adapters: dict[str, Adapter] = {}


def register_adapters(config: Config) -> None:
    """등록 표를 새로 만든다. 키가 없는 어댑터도 등록하고 "미설정"으로 알린다."""
    _adapters.clear()
    for factory in ADAPTER_FACTORIES:
        adapter = factory(config)
        _adapters[adapter.name] = adapter
        logger.info("어댑터 %s: %s", adapter.name, "설정됨" if adapter.available() else "미설정")


def adapters() -> list[Adapter]:
    """등록된 어댑터 전체. 등록한 순서다."""
    return list(_adapters.values())


def get(name: str) -> Adapter | None:
    """이름으로 어댑터를 찾는다. 등록되지 않았으면 `None`이다."""
    return _adapters.get(name)


def notifiers() -> list[Adapter]:
    """알림을 보낼 채널(`Notifier`). 등록되지 않았거나 설정되지 않은 채널은 건너뛴다."""
    found = [_adapters[name] for name in NOTIFIER_NAMES if name in _adapters]
    return [adapter for adapter in found if adapter.available()]


def text_writer() -> TextWriter | None:
    """문장을 쓸 어댑터(`TextWriter`). 등록되지 않았거나 설정되지 않았으면 `None`이다."""
    adapter = _adapters.get(TEXT_WRITER_NAME)
    if adapter is None or not adapter.available():
        return None
    # 이 이름으로 등록한 어댑터는 문장 작성을 구현한다
    return cast(TextWriter, adapter)


def route(session: Session, data_kind: DataKind, market: Market, kind: SymbolKind) -> list[Adapter]:
    """이 데이터를 받을 어댑터를 설정값의 순서대로 돌려준다.

    등록되지 않았거나 `available()`이 거짓인 어댑터는 건너뛴다. 설정에 없는 시장은 빈 목록이다.
    """
    order: dict[str, list[str]] = settings.get(session, f"route.{data_kind}")
    names = order.get(market, [])
    # 지수의 순서를 따로 둔 시장만 `{시장}_INDEX`를 쓴다(미국 지수는 yahoo만 준다)
    if kind == SymbolKind.INDEX:
        names = order.get(f"{market}_INDEX", names)
    found = [_adapters[name] for name in names if name in _adapters]
    return [adapter for adapter in found if adapter.available()]
