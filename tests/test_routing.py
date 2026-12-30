import logging

import pytest
from sqlalchemy.orm import Session

from alpha_desk import routing, settings
from alpha_desk.config import Config
from alpha_desk.domain import DataKind, Market, SymbolKind
from alpha_desk.web.app import create_app


class FakeAdapter:
    def __init__(self, name: str, available: bool = True) -> None:
        self.name = name
        self._available = available

    def available(self) -> bool:
        return self._available

    def check(self) -> None:
        return None


def _register(monkeypatch: pytest.MonkeyPatch, config: Config, *fakes: FakeAdapter) -> None:
    factories = [lambda _config, fake=fake: fake for fake in fakes]
    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", factories)
    routing.register_adapters(config)


def _names(session: Session, data_kind: DataKind, market: Market, kind: SymbolKind) -> list[str]:
    return [adapter.name for adapter in routing.route(session, data_kind, market, kind)]


def test_route_follows_setting_order(
    monkeypatch: pytest.MonkeyPatch, config: Config, session: Session
) -> None:
    _register(monkeypatch, config, FakeAdapter("yahoo"), FakeAdapter("kiwoom"))
    bars = DataKind.DAILY_BARS
    assert _names(session, bars, Market.US, SymbolKind.STOCK) == ["kiwoom", "yahoo"]
    assert _names(session, bars, Market.US, SymbolKind.ETF) == ["kiwoom", "yahoo"]
    assert _names(session, bars, Market.US, SymbolKind.INDEX) == ["yahoo"]
    assert _names(session, bars, Market.KR, SymbolKind.STOCK) == ["kiwoom"]
    assert _names(session, bars, Market.KR, SymbolKind.INDEX) == ["kiwoom"]  # 지수 순서가 없다
    assert _names(session, DataKind.INVESTOR_FLOWS, Market.KR, SymbolKind.STOCK) == ["kiwoom"]
    assert _names(session, DataKind.INVESTOR_FLOWS, Market.US, SymbolKind.STOCK) == []


def test_route_uses_changed_setting(
    monkeypatch: pytest.MonkeyPatch, config: Config, session: Session
) -> None:
    _register(monkeypatch, config, FakeAdapter("kiwoom"), FakeAdapter("yahoo"))
    settings.put(session, "route.daily_bars", {"US": ["yahoo", "kiwoom"]})
    assert _names(session, DataKind.DAILY_BARS, Market.US, SymbolKind.STOCK) == ["yahoo", "kiwoom"]
    assert _names(session, DataKind.DAILY_BARS, Market.US, SymbolKind.INDEX) == ["yahoo", "kiwoom"]
    assert _names(session, DataKind.DAILY_BARS, Market.KR, SymbolKind.STOCK) == []


def test_route_skips_unavailable_and_unregistered(
    monkeypatch: pytest.MonkeyPatch, config: Config, session: Session
) -> None:
    _register(monkeypatch, config, FakeAdapter("kiwoom", available=False), FakeAdapter("yahoo"))
    assert _names(session, DataKind.DAILY_BARS, Market.US, SymbolKind.STOCK) == ["yahoo"]
    assert _names(session, DataKind.DAILY_BARS, Market.KR, SymbolKind.STOCK) == []
    _register(monkeypatch, config, FakeAdapter("kiwoom"))  # yahoo는 등록되지 않았다
    assert _names(session, DataKind.DAILY_BARS, Market.US, SymbolKind.STOCK) == ["kiwoom"]


def test_register_adapters_rebuilds_table(monkeypatch: pytest.MonkeyPatch, config: Config) -> None:
    kiwoom = FakeAdapter("kiwoom", available=False)
    _register(monkeypatch, config, kiwoom, FakeAdapter("yahoo"))
    assert [adapter.name for adapter in routing.adapters()] == ["kiwoom", "yahoo"]
    assert routing.get("kiwoom") is kiwoom and routing.get("dart") is None
    _register(monkeypatch, config, FakeAdapter("yahoo"))
    assert [adapter.name for adapter in routing.adapters()] == ["yahoo"]


def test_create_app_registers_adapters_without_keys(
    monkeypatch: pytest.MonkeyPatch, config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[Config] = []

    def factory(config: Config) -> FakeAdapter:
        seen.append(config)
        return FakeAdapter("kiwoom", available=False)

    monkeypatch.setattr(routing, "ADAPTER_FACTORIES", [factory])
    with caplog.at_level(logging.INFO, logger="alpha_desk.routing"):
        app = create_app(config, run_scheduler=False)  # 키가 없어도 시작한다
    assert seen == [config]
    assert [adapter.name for adapter in routing.adapters()] == ["kiwoom"]
    assert "어댑터 kiwoom: 미설정" in caplog.text
    with app.state.session_factory() as session:
        assert routing.route(session, DataKind.DAILY_BARS, Market.KR, SymbolKind.STOCK) == []


def test_route_m3_kinds_read_their_settings(
    monkeypatch: pytest.MonkeyPatch, config: Config, session: Session
) -> None:
    _register(monkeypatch, config, FakeAdapter("dart"), FakeAdapter("edgar", available=False))
    for data_kind in (DataKind.DISCLOSURES, DataKind.FINANCIALS):
        assert _names(session, data_kind, Market.KR, SymbolKind.STOCK) == ["dart"]
        assert _names(session, data_kind, Market.US, SymbolKind.STOCK) == []  # 미설정


def test_adapter_factories_include_all_adapters(config: Config) -> None:
    # 만들기만 한다. 키가 없으면 미설정이고 외부를 부르지 않는다
    names = [factory(config).name for factory in routing.ADAPTER_FACTORIES]
    assert names == [
        "kiwoom",
        "yahoo",
        "dart",
        "edgar",
        "ecos",
        "fred",
        "goldapi",
        "bls",
        "bea",
        "naver",
        "finnhub",
        "gemini",
        "telegram",
        "discord",
    ]


def test_news_and_text_adapters_are_registered_but_unset_without_keys(
    config: Config, session: Session
) -> None:
    # 수집 상태 화면의 어댑터 점검에 함께 나온다. 키가 없으면 뉴스 연결과 문장 작성에서 빠진다
    routing.register_adapters(config)
    for name, method in (("naver", "news"), ("finnhub", "news"), ("gemini", "write")):
        adapter = routing.get(name)
        assert adapter is not None and hasattr(adapter, method)
        assert not adapter.available()
    assert hasattr(routing.get("finnhub"), "events")
    for market in (Market.KR, Market.US):
        assert _names(session, DataKind.NEWS, market, SymbolKind.STOCK) == []
    assert routing.text_writer() is None


def test_route_news_reads_its_setting(
    monkeypatch: pytest.MonkeyPatch, config: Config, session: Session
) -> None:
    _register(monkeypatch, config, FakeAdapter("naver"), FakeAdapter("finnhub"))
    assert _names(session, DataKind.NEWS, Market.KR, SymbolKind.STOCK) == ["naver"]
    assert _names(session, DataKind.NEWS, Market.US, SymbolKind.STOCK) == ["finnhub"]


def test_text_writer_returns_available_gemini(
    monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    gemini = FakeAdapter("gemini")
    _register(monkeypatch, config, FakeAdapter("kiwoom"), gemini)
    assert routing.text_writer() is gemini
    _register(monkeypatch, config, FakeAdapter("gemini", available=False))
    assert routing.text_writer() is None  # 미설정
    _register(monkeypatch, config, FakeAdapter("kiwoom"))
    assert routing.text_writer() is None  # 등록되지 않았다


def test_notifier_adapters_are_registered_but_unset_without_keys(config: Config) -> None:
    # 수집 상태 화면의 어댑터 점검에 함께 나온다. 값이 없으면 알림을 보낼 채널이 아니다
    routing.register_adapters(config)
    for name in routing.NOTIFIER_NAMES:
        adapter = routing.get(name)
        assert adapter is not None and hasattr(adapter, "send")
        assert not adapter.available()
    assert routing.notifiers() == []


def test_macro_and_event_adapters_are_found_by_name(config: Config) -> None:
    # 거시지표와 이벤트는 연결 설정 없이 이름으로 찾는다. 키가 없는 어댑터도 등록은 된다
    routing.register_adapters(config)
    for name in ("ecos", "fred", "goldapi", "yahoo"):
        adapter = routing.get(name)
        assert adapter is not None and hasattr(adapter, "macro_points")
    for name in ("bls", "bea", "fred"):
        adapter = routing.get(name)
        assert adapter is not None and hasattr(adapter, "set_releases")
        assert hasattr(adapter, "events")
    available = {adapter.name for adapter in routing.adapters() if adapter.available()}
    assert available == {"yahoo", "bea"}  # 키가 필요 없는 둘뿐이다


def test_notifiers_returns_available_channels_in_fixed_order(
    monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    fakes = [FakeAdapter("discord"), FakeAdapter("kiwoom"), FakeAdapter("telegram")]
    _register(monkeypatch, config, *fakes)
    assert [adapter.name for adapter in routing.notifiers()] == ["telegram", "discord"]
    _register(monkeypatch, config, FakeAdapter("telegram", available=False), FakeAdapter("discord"))
    assert [adapter.name for adapter in routing.notifiers()] == ["discord"]


def test_notifiers_is_empty_when_channels_are_not_registered(
    monkeypatch: pytest.MonkeyPatch, config: Config
) -> None:
    _register(monkeypatch, config, FakeAdapter("kiwoom"), FakeAdapter("yahoo"))
    assert routing.notifiers() == []
